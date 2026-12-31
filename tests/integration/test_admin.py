import json
from uuid import uuid4

import httpx
import pytest
from django.contrib.auth.models import Permission, User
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


def test_admin_retries_only_unmatched_refunds(admin_client, refund_webhook_payload):
    def record(reference):
        return WebhookProcessor.store_event(
            {**refund_webhook_payload, "referenceNumber": reference}, "127.0.0.1"
        )[0]

    def pay(reference):
        return Payment.objects.create(
            ecommerce_id=uuid4(),
            total=3,
            status="COMPLETED",
            reference_number=reference,
        )

    first, second = record("first"), record("second")
    url = reverse("admin:django_athm_webhookevent_changelist")
    batch = {
        "action": "reprocess_events",
        "_selected_action": [first.pk, second.pk],
        "confirm": "yes",
    }
    assert admin_client.post(url, batch).status_code == 302
    assert not Refund.objects.exists()
    payment = pay("first")
    detail = reverse("admin:django_athm_payment_change", args=[payment.pk])
    assert b"No webhook events" in admin_client.get(detail).content
    assert admin_client.post(url, batch).status_code == 302
    assert Refund.objects.get().payment == payment
    assert WebhookEvent.objects.get(processed=False) == second
    pay("second")
    for _ in range(2):
        assert admin_client.post(url, batch).status_code == 302
    assert (
        Refund.objects.count()
        == WebhookEvent.objects.filter(processed=True).count()
        == 2
    )
    assert (
        admin_client.get(reverse("admin:django_athm_refund_changelist")).status_code
        == 200
    )


def test_admin_replays_then_confirms_full_refund(
    admin_client, payment_completed_webhook_payload, refund_webhook_payload, athm_http
):
    event, _ = WebhookProcessor.store_event(
        payment_completed_webhook_payload, "127.0.0.1"
    )
    replay = reverse("admin:django_athm_webhookevent_changelist")
    post = {
        "action": "reprocess_events",
        "_selected_action": str(event.pk),
        "confirm": "yes",
    }
    preview = admin_client.post(
        replay, {"action": "reprocess_events", "_selected_action": str(event.pk)}
    )
    assert preview.status_code == 200
    assert not Payment.objects.exists()
    assert admin_client.post(replay, post).status_code == 302
    event.refresh_from_db()
    assert event.processed and event.payment.is_refundable
    payment = event.payment
    payments = reverse("admin:django_athm_payment_changelist")
    post = {"action": "refund_selected_payments", "_selected_action": str(payment.pk)}
    assert admin_client.post(payments, post).status_code == 200
    athm_http.assert_not_called()
    post["confirm"] = "yes"
    athm_http.side_effect = [
        httpx.Response(200, json={"status": "error", "message": "rejected"})
    ]
    failure = admin_client.post(payments, post, follow=True)
    assert b"1 refund(s) failed" in failure.content
    assert Payment.objects.get().is_refundable and not Refund.objects.exists()
    athm_http.side_effect = [
        httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "refund": {
                        "status": "COMPLETED",
                        "referenceNumber": "refunded",
                        "refundedAmount": 3,
                    },
                    "originalTransaction": {
                        "referenceNumber": payment.reference_number,
                        "totalRefundedAmount": 3,
                    },
                },
            },
        )
    ]
    assert admin_client.post(payments, post).status_code == 302
    assert (
        json.loads(athm_http.call_args.args[0].content)["referenceNumber"]
        == payment.reference_number
    )
    assert Refund.objects.get().payment == payment
    notification = {**refund_webhook_payload, "referenceNumber": "refunded"}
    assert (
        admin_client.post(
            "/athm/webhook/", notification, content_type="application/json"
        ).status_code
        == 200
    )
    assert Refund.objects.get().webhook_events.get().processed
    assert Payment.objects.get().total_refunded_amount == 3
    assert not Payment.objects.get().is_refundable
    for obj in (payment, payment.client, event, Refund.objects.get()):
        name = f"admin:django_athm_{obj._meta.model_name}"
        assert admin_client.get(reverse(f"{name}_changelist")).status_code == 200
        detail = admin_client.get(reverse(f"{name}_change", args=[obj.pk]))
        assert detail.status_code == 200
        assert not detail.context["has_change_permission"]


def test_webhook_installation_from_admin(admin_client, athm_http):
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
    assert admin_client.post(url, {"url": "https://example.org/"}).status_code == 302
    assert (
        json.loads(athm_http.call_args.args[0].content)["listenerURL"]
        == "https://example.org/"
    )
