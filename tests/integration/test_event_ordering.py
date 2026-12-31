import pytest

from django_athm import signals
from django_athm.models import Payment, WebhookEvent

pytestmark = pytest.mark.django_db


def deliver(client, payload):
    response = client.post("/athm/webhook/", payload, content_type="application/json")
    assert response.status_code == 200


@pytest.mark.parametrize(
    ("status", "expected", "signal"),
    [
        ("CANCEL", Payment.Status.CANCEL, signals.payment_cancelled),
        ("expired", Payment.Status.EXPIRED, signals.payment_expired),
    ],
)
def test_terminal_transitions(
    client,
    provider,
    status,
    expected,
    signal,
    payment_completed_webhook_payload,
    mocker,
    django_capture_on_commit_callbacks,
):
    payload = payment_completed_webhook_payload
    provider["status"] = "CANCEL"
    notice = {**payload, "status": status}
    sent = mocker.spy(signal, "send_robust")
    other = "expired" if status == "CANCEL" else "CANCEL"
    opposite = mocker.spy(
        signals.payment_expired if status == "CANCEL" else signals.payment_cancelled,
        "send_robust",
    )
    with django_capture_on_commit_callbacks(execute=True):
        deliver(client, notice)
        deliver(client, notice)
        deliver(client, {**payload, "status": other})
        sent.assert_not_called()
    payment = Payment.objects.get()
    assert payment.status == expected
    sent.assert_called_once_with(sender=Payment, payment=payment)
    opposite.assert_not_called()

    provider["status"] = "COMPLETED"
    deliver(client, payload)
    payment.refresh_from_db()
    assert payment.status == Payment.Status.COMPLETED


def test_late_cancel_cannot_reverse_completion(
    client, provider, payment_completed_webhook_payload
):
    for status in ("COMPLETED", "CANCEL", "expired"):
        deliver(client, {**payment_completed_webhook_payload, "status": status})
    assert Payment.objects.get().status == Payment.Status.COMPLETED


def test_non_checkout_events_are_recorded_without_orders(
    client, provider, payment_completed_webhook_payload
):
    for kind in ("simulated", "payment", "donation"):
        deliver(client, {**payment_completed_webhook_payload, "transactionType": kind})
    for total in ("3.00", "4.00", "3.00"):
        deliver(
            client,
            {
                "transactionType": "ecommerce",
                "status": "expired",
                "date": "2020-01-01 12:00:00.0",
                "referenceNumber": "",
                "total": total,
            },
        )
    assert WebhookEvent.objects.filter(processed=True).count() == 5
    assert not Payment.objects.exists()


def test_invalid_delivery_does_not_reserve_an_order_key(
    client, provider, payment_completed_webhook_payload
):
    payload = {**payment_completed_webhook_payload, "phoneNumber": 0}
    for invalid in (
        b"{",
        {**payload, "total": "bad"},
        {**payload, "referenceNumber": ""},
    ):
        deliver(client, invalid)
    assert not WebhookEvent.objects.exists()
    provider["phoneNumber"] = None
    deliver(client, payload)
    payment = WebhookEvent.objects.get().payment
    assert payment.is_successful and payment.client_id is None
