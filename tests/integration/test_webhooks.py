from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest
from django.db import connection, connections
from django.test import Client

from django_athm import signals
from django_athm.models import Payment, WebhookEvent

pytestmark = pytest.mark.django_db(transaction=True)


def test_completed_then_refunded(
    settings, mocker, payment_completed_webhook_payload, refund_webhook_payload
):
    settings.MIDDLEWARE = [
        *settings.MIDDLEWARE,
        "django.contrib.auth.middleware.LoginRequiredMiddleware",
    ]
    client = Client(enforce_csrf_checks=True)
    completed = mocker.spy(signals.payment_completed, "send_robust")
    refunded = mocker.spy(signals.refund_sent, "send_robust")
    refund_webhook_payload.update(name="", email="updated@example.org")
    for payload in (payment_completed_webhook_payload, refund_webhook_payload):
        for status in ("COMPLETED", "completed"):
            response = client.post(
                "/athm/webhook/",
                {**payload, "status": status},
                content_type="application/json",
            )
            assert response.status_code == 200

    payment = Payment.objects.get()
    assert payment.net_amount == Decimal("2.93")
    assert payment.client.phone_number == "7875551234"
    assert payment.client.name == payment.customer_name
    assert payment.client.email == "updated@example.org"
    assert not payment.is_refundable
    refund = payment.refunds.get()
    assert refund.amount == payment.total_refunded_amount == Decimal("3")
    assert refund.client == payment.client
    assert WebhookEvent.objects.filter(processed=True, payment=payment).count() == 2
    completed.assert_called_once_with(sender=Payment, payment=payment)
    refunded.assert_called_once_with(
        sender=type(refund), refund=refund, payment=payment
    )


def test_early_refund_retries_after_payment(
    client, payment_completed_webhook_payload, refund_webhook_payload
):
    def deliver(payload):
        return client.post(
            "/athm/webhook/", payload, content_type="application/json"
        ).status_code

    assert deliver({**refund_webhook_payload, "total": 0}) == 200
    assert not WebhookEvent.objects.exists()
    assert deliver(refund_webhook_payload) == 503
    assert not WebhookEvent.objects.get().processed
    assert deliver(payment_completed_webhook_payload) == 200
    assert deliver(refund_webhook_payload) == 200
    payment = Payment.objects.get()
    assert payment.refunds.get().amount == payment.total_refunded_amount == 3
    assert WebhookEvent.objects.filter(processed=True, payment=payment).count() == 2

    excess = {
        **refund_webhook_payload,
        "referenceNumber": "second",
        "referenceTransactionId": payment.reference_number,
    }
    assert deliver(excess) == 503
    assert payment.refunds.count() == 1
    assert WebhookEvent.objects.get(processed=False).payload == excess


def test_concurrent_redelivery_commits_one_payment(
    payment_completed_webhook_payload, mocker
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
