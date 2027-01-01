import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import httpx
import pytest
from django.core.management import call_command
from django.db import connection, connections
from django.test import Client

from django_athm import signals
from django_athm.models import Payment, WebhookEvent
from django_athm.services import PaymentService

pytestmark = pytest.mark.django_db(transaction=True)


def test_corrected_delivery_after_report_binds_only_verified_checkout(
    settings, mocker, payment_completed_webhook_payload, provider
):
    settings.MIDDLEWARE = [
        *settings.MIDDLEWARE,
        "django.contrib.auth.middleware.LoginRequiredMiddleware",
    ]
    client = Client(enforce_csrf_checks=True)
    completed = mocker.spy(signals.payment_completed, "send_robust")
    payment = Payment.objects.create(
        ecommerce_id=provider["ecommerceId"], total=3, status="CONFIRM"
    )
    payload = {**payment_completed_webhook_payload, "email": "untrusted@example.org"}

    def deliver(body):
        return client.post(
            "/athm/webhook/", body, content_type="application/json"
        ).status_code

    assert deliver({**payload, "total": 1}) == 503
    provider["status"] = "CONFIRM"
    assert deliver(payload) == 503
    completed.assert_not_called()
    assert not WebhookEvent.objects.get().processed
    provider["status"] = "COMPLETED"
    call_command("athm_sync", from_date="2025-12-08", to_date="2025-12-08")
    imported = Payment.objects.get(report_only=True)
    assert imported.reference_number == provider["referenceNumber"].split("-")[1]
    assert not imported.is_refundable
    imported.total = 4
    imported.save()
    assert deliver(payload) == 503
    payment.refresh_from_db()
    assert payment.status == "CONFIRM" and payment.reference_number is None
    imported.refresh_from_db()
    imported.total = 3
    imported.total_refunded_amount = 1
    imported.save()
    assert deliver(payload) == deliver(payload) == 200
    payment.refresh_from_db()
    call_command("athm_sync", from_date="2025-12-08", to_date="2025-12-08")
    assert Payment.objects.get().reference_number == provider["referenceNumber"]
    assert payment.refundable_amount == 2
    assert payment.is_successful and payment.net_amount == Decimal("2.93")
    assert payment.client.phone_number == "7875551234"
    assert payment.customer_email == provider["email"]
    assert WebhookEvent.objects.get(processed=True).payment == payment
    completed.assert_called_once_with(sender=Payment, payment=payment)


def test_early_refund_uses_actual_cumulative_balance(
    client,
    provider,
    payment_completed_webhook_payload,
    refund_webhook_payload,
    athm_http,
):
    def deliver(payload):
        return client.post(
            "/athm/webhook/", payload, content_type="application/json"
        ).status_code

    provider.update(total=10, totalRefundedAmount=3)
    payload = {
        **refund_webhook_payload,
        "total": 2,
        "totalRefundedAmount": 10,
        "referenceTransactionId": provider["referenceNumber"].split("-")[1],
    }
    assert deliver({**payload, "total": 0}) == 200
    assert not WebhookEvent.objects.exists()
    assert deliver(payload) == 503
    assert not WebhookEvent.objects.get().processed
    assert deliver({**payment_completed_webhook_payload, "total": 10}) == 200
    payment = Payment.objects.get()
    assert payment.refundable_amount == 7
    provider["totalRefundedAmount"] = 5
    assert deliver(payload) == deliver(payload) == 200
    payment.refresh_from_db()
    assert payment.refundable_amount == 5
    assert not payment.refunds.exists()
    assert WebhookEvent.objects.filter(processed=True, payment=payment).count() == 2
    assert deliver({**payload, "referenceTransactionId": "other"}) == 503
    lookup = athm_http.side_effect

    def refund(request, **kwargs):
        if not request.url.path.endswith("/refund"):
            return lookup(request)
        assert json.loads(request.content)["amount"] == "5.00"
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "refund": {
                        "status": "COMPLETED",
                        "refundedAmount": 5,
                        "referenceNumber": "last",
                    },
                    "originalTransaction": {**provider, "totalRefundedAmount": 10},
                },
            },
        )

    athm_http.side_effect = refund
    assert PaymentService.refund(payment).amount == 5
    payment.refresh_from_db()
    assert payment.refundable_amount == 0


def test_concurrent_redelivery_commits_one_payment(
    payment_completed_webhook_payload, mocker, provider
):
    if not connection.features.has_select_for_update:
        pytest.skip("Requires row locking")
    start = Barrier(2, timeout=10)
    completed = mocker.spy(signals.payment_completed, "send_robust")

    def deliver():
        try:
            start.wait()
            return (
                Client()
                .post(
                    "/athm/webhook/",
                    payment_completed_webhook_payload,
                    content_type="application/json",
                )
                .status_code
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        deliveries = [pool.submit(deliver) for _ in range(2)]
        assert [delivery.result(timeout=15) for delivery in deliveries] == [200, 200]
    assert WebhookEvent.objects.get().payment == Payment.objects.get()
    completed.assert_called_once()
