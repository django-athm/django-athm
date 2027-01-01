import json
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission, User
from django.db import DatabaseError
from django.urls import reverse

from django_athm.models import Payment, Refund, WebhookEvent
from django_athm.services import WebhookProcessor

pytestmark = pytest.mark.django_db


def test_view_only_staff_cannot_move_money_or_redirect_events(client, athm_http):
    staff = User.objects.create_user("support", is_staff=True)
    staff.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="django_athm", codename__startswith="view_"
        )
    )
    client.force_login(staff)
    install = reverse("admin:django_athm_webhookevent_install_webhooks")
    for model, action in [
        ("payment", "refund_selected_payments"),
        ("webhookevent", "reprocess_events"),
    ]:
        page = client.get(reverse(f"admin:django_athm_{model}_changelist"))
        assert page.status_code == 200
        assert action.encode() not in page.content
        assert install.encode() not in page.content
    payment = Payment.objects.create(
        ecommerce_id=uuid4(), total=3, status="COMPLETED", reference_number="paid"
    )
    client.post(
        reverse("admin:django_athm_payment_changelist"),
        {
            "action": "refund_selected_payments",
            "_selected_action": str(payment.pk),
            "confirm": "yes",
        },
    )
    assert Payment.objects.get().is_refundable
    assert client.post(install, {"url": "https://example.com/"}).status_code == 403
    athm_http.assert_not_called()


def test_admin_retries_only_unmatched_refunds(
    admin_client, refund_webhook_payload, provider
):
    for ref in ("first", "second"):
        payload = {**refund_webhook_payload, "referenceNumber": ref}
        response = admin_client.post(
            "/athm/webhook/", payload, content_type="application/json"
        )
        assert response.status_code == 503

    url = reverse("admin:django_athm_webhookevent_changelist")
    batch = {
        "action": "reprocess_events",
        "_selected_action": list(WebhookEvent.objects.values_list("pk", flat=True)),
        "confirm": "yes",
    }
    assert admin_client.post(url, batch).status_code == 302
    assert not Refund.objects.exists()
    for ref in ("first", "second"):
        payment = Payment.objects.create(
            ecommerce_id=uuid4(), total=3, status="COMPLETED", reference_number=ref
        )
        provider.update(referenceNumber=ref, totalRefundedAmount=3)
        assert admin_client.post(url, batch).status_code == 302
        payment.refresh_from_db()
        assert payment.total_refunded_amount == 3
    assert admin_client.post(url, batch).status_code == 302
    assert not Refund.objects.exists()
    assert not WebhookEvent.objects.filter(processed=False).exists()


@pytest.mark.parametrize("history_fails", [False, True])
def test_admin_replays_then_confirms_full_refund(
    admin_client,
    admin_user,
    history_fails,
    payment_completed_webhook_payload,
    refund_webhook_payload,
    athm_http,
    provider,
):
    event, _ = WebhookProcessor.store_event(
        payment_completed_webhook_payload, "127.0.0.1"
    )
    replay = reverse("admin:django_athm_webhookevent_changelist")
    post = {"action": "reprocess_events", "_selected_action": event.pk}
    preview = admin_client.post(replay, post)
    assert preview.status_code == 200
    assert not Payment.objects.exists()
    assert admin_client.post(replay, {**post, "confirm": "yes"}).status_code == 302
    event.refresh_from_db()
    assert event.processed and event.payment.is_refundable
    payment = event.payment
    payments = reverse("admin:django_athm_payment_changelist")
    post = {"action": "refund_selected_payments", "_selected_action": payment.pk}
    pending = Payment.objects.create(ecommerce_id=uuid4(), total=3)
    preview = admin_client.post(
        payments, {**post, "_selected_action": [payment.pk, pending.pk]}
    )
    assert str(payment.pk).encode() in preview.content
    assert str(pending.pk).encode() not in preview.content
    athm_http.reset_mock()
    assert admin_client.post(payments, {**post, "confirm": "yes"}).status_code == 403
    post["confirm"] = preview.context["confirmation"]
    pending.status = "COMPLETED"
    pending.reference_number = "other"
    pending.save()
    admin_client.post(payments, {**post, "_selected_action": [payment.pk, pending.pk]})
    Payment.objects.filter(pk=payment.pk).update(total_refunded_amount=1)
    admin_client.post(payments, post)
    athm_http.assert_not_called()
    Payment.objects.filter(pk=payment.pk).update(total_refunded_amount=0)
    provider["totalRefundedAmount"] = 1
    failure = admin_client.post(payments, post, follow=True)
    assert b"1 unconfirmed refund" in failure.content
    assert not payment.operations.exists()
    provider["totalRefundedAmount"] = 0
    athm_http.reset_mock()
    data = {
        "refund": {
            "status": "COMPLETED",
            "referenceNumber": "1234567890abcdef1234567890abcdef",
            "dailyTransactionId": "3",
            "refundedAmount": 3,
        },
        "originalTransaction": {
            "referenceNumber": payment.reference_number,
            "totalRefundedAmount": 3,
            "total": 3,
            "status": "COMPLETED",
        },
    }
    athm_http.side_effect = [
        httpx.Response(
            200,
            json={
                "status": "success",
                "data": {"ecommerceStatus": "COMPLETED", **provider},
            },
        ),
        httpx.Response(200, json=[provider]),
        httpx.Response(200, json={"status": "success", "data": data}),
        httpx.Response(200, json=[{**provider, "totalRefundedAmount": 3}]),
    ]
    if history_fails:
        with patch(
            "django_athm.admin.PaymentAdmin.log_change", side_effect=DatabaseError
        ):
            result = admin_client.post(payments, post, follow=True)
        assert (
            b"The refund went through. Django could not save the admin history entry."
            in result.content
        )
        assert b"Refunded 1 payment" in result.content
        assert b"unconfirmed refund" not in result.content
    else:
        assert admin_client.post(payments, post).status_code == 302
    sent = json.loads(athm_http.call_args.args[0].content)
    assert sent["referenceNumber"] == payment.reference_number
    assert json.loads(athm_http.call_args.args[0].content)["amount"] == "3.00"
    assert admin_client.post(payments, post).status_code == 302
    assert athm_http.call_count == 3
    refund = payment.refunds.get()
    if not history_fails:
        entry = LogEntry.objects.get(object_id=str(payment.pk))
        assert entry.user == admin_user
        assert (
            "$3.00" in entry.change_message and str(refund.pk) in entry.change_message
        )
    notification = {
        **refund_webhook_payload,
        "referenceNumber": f"12345678-{refund.reference_number}",
    }
    response = admin_client.post(
        "/athm/webhook/", notification, content_type="application/json"
    )
    assert response.status_code == 200
    assert refund.webhook_events.get().processed
    payment.refresh_from_db()
    assert payment.total_refunded_amount == 3 and not payment.is_refundable
    for obj in (payment, payment.client, event, refund):
        name = f"admin:django_athm_{obj._meta.model_name}"
        assert admin_client.get(reverse(f"{name}_changelist")).status_code == 200
        detail = admin_client.get(reverse(f"{name}_change", args=[obj.pk]))
        assert detail.status_code == 200
        assert not detail.context["has_change_permission"]
        if obj in (payment, refund):
            link = reverse("admin:django_athm_client_change", args=[payment.client_id])
            assert link.encode() in detail.content


def test_webhook_installation_from_admin(admin_client, athm_http, caplog):
    url = reverse("admin:django_athm_webhookevent_install_webhooks")
    page = admin_client.get(url, secure=True)
    assert page.context["form"].initial["url"] == "https://testserver/athm/webhook/"
    rejected = admin_client.post(url, {"url": "http://example.org/"})
    assert "url" in rejected.context["form"].errors
    athm_http.assert_not_called()
    athm_http.side_effect = [
        httpx.Response(200, json={"status": "error", "message": "private details"}),
        httpx.Response(200, json={"status": "success"}),
    ]
    failure = admin_client.post(url, {"url": "https://example.org/"})
    assert b"Webhook installation failed" in failure.content
    assert b"private details" not in failure.content
    assert "private details" not in caplog.text
    assert admin_client.post(url, {"url": "https://example.org/"}).status_code == 302
    assert (
        json.loads(athm_http.call_args.args[0].content)["listenerURL"]
        == "https://example.org/"
    )
