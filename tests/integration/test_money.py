import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from uuid import uuid4

import httpx
import pytest
from athm.exceptions import ATHMovilError
from django.db import IntegrityError, connection, connections, transaction
from django.test import Client

from django_athm.models import Payment, Refund
from django_athm.services import PaymentService

pytestmark = pytest.mark.django_db(transaction=True)


def test_conflicting_requests_while_authorization_is_in_flight(client, athm_http):
    if not connection.features.has_select_for_update:
        pytest.skip("Requires row locking")
    pk = str(uuid4())
    Payment.objects.create(ecommerce_id=pk, total=3, status="CONFIRM")
    session = client.session
    session[f"athm_auth_{pk}"] = "secret"
    session.save()
    started, release = Event(), Event()

    def authorize(request, **kwargs):
        if request.url.path.endswith("/findPayment"):
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {
                        "ecommerceId": pk,
                        "total": 3,
                        "ecommerceStatus": "CONFIRM",
                    },
                },
            )
        assert request.url.path.endswith("/authorization")
        started.set()
        assert release.wait(10)
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "ecommerceId": pk,
                    "total": 3,
                    "ecommerceStatus": "COMPLETED",
                    "referenceNumber": "paid",
                },
            },
        )

    def submit(action):
        browser = Client()
        browser.cookies = client.cookies.copy()
        try:
            return browser.post(
                f"/athm/api/{action}/",
                {"ecommerce_id": pk},
                content_type="application/json",
            ).status_code
        finally:
            connections.close_all()

    athm_http.side_effect = authorize
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(submit, "authorize")
        try:
            assert started.wait(10)
            assert submit("authorize") == submit("cancel") == 409
        finally:
            release.set()
        assert first.result() == 200
    assert athm_http.call_count == 2
    assert Payment.objects.get().reference_number == "paid"


def refund_response(row, amount, cumulative, *, refund=None, original=None):
    data = {
        "refund": {
            "referenceNumber": row["referenceNumber"],
            "refundedAmount": amount,
            "status": "COMPLETED",
            **(refund or {}),
        },
        "originalTransaction": {
            **row,
            "totalRefundedAmount": cumulative,
            **(original or {}),
        },
    }
    return httpx.Response(200, json={"status": "success", "data": data})


def test_two_partial_refunds_with_same_provider_reference(
    client, athm_http, provider, refund_webhook_payload
):
    payment = Payment.objects.create(
        ecommerce_id=provider["ecommerceId"],
        total=3,
        status="COMPLETED",
        reference_number=provider["referenceNumber"],
    )
    payment.refresh_from_db()
    ledger = athm_http.side_effect
    sent = []

    def reply(request, **kwargs):
        if request.url.path.endswith(("/findPayment", "/searchTransaction")):
            return ledger(request)
        assert (
            json.loads(request.content)["referenceNumber"]
            == provider["referenceNumber"]
        )
        sent.append(json.loads(request.content)["amount"])
        provider["totalRefundedAmount"] += 1
        return refund_response(
            {**provider, "referenceNumber": provider["referenceNumber"].split("-")[1]},
            1,
            provider["totalRefundedAmount"],
        )

    athm_http.side_effect = reply
    for key in ("return-1", "return-2"):
        PaymentService.refund(payment, Decimal("1"), idempotency_key=key)
        payment.refresh_from_db()
        with pytest.raises(ValueError):
            PaymentService.refund(payment, Decimal("1"), idempotency_key=key)
    assert sent == ["1.00", "1.00"]
    assert payment.refunds.count() == 2 and payment.refundable_amount == 1
    notice = {**refund_webhook_payload, "referenceTransactionId": "wrong", "total": 1}
    assert (
        client.post(
            "/athm/webhook/", notice, content_type="application/json"
        ).status_code
        == 503
    )
    provider["totalRefundedAmount"] = 3
    with pytest.raises(ValueError):
        PaymentService.refund(payment)
    assert len(sent) == 2


@pytest.mark.parametrize(
    "failure",
    [
        "lost",
        "database",
        {"refund": {"status": "PENDING"}},
        {"refund": {"referenceNumber": " "}},
        {"refund": {"refundedAmount": 2}},
        {"original": {"referenceNumber": "another-payment"}},
        {"original": {"status": "CANCEL"}},
        {"original": {"total": 8}},
        {"original": {"totalRefundedAmount": 7}},
    ],
)
def test_unresolved_refund_blocks_all_retries(athm_http, provider, mocker, failure):
    payment = Payment.objects.create(
        ecommerce_id=provider["ecommerceId"],
        total=3,
        status="COMPLETED",
        reference_number=provider["referenceNumber"],
    )
    payment.refresh_from_db()
    with transaction.atomic(), pytest.raises(RuntimeError):
        PaymentService.refund(payment)
    if failure == "lost":
        result = httpx.ReadTimeout("lost")
    elif failure == "database":
        mocker.patch.object(
            Refund.objects, "create", side_effect=IntegrityError("local write failed")
        )
        result = refund_response(provider, 1, 1)
    else:
        result = refund_response(provider, 1, 1, **failure)
    athm_http.reset_mock()
    lookup = athm_http.side_effect
    athm_http.side_effect = [
        httpx.Response(
            200,
            json={
                "status": "success",
                "data": {"ecommerceStatus": "COMPLETED", **provider},
            },
        ),
        httpx.Response(200, json=[provider]),
        result,
    ]
    with pytest.raises((IntegrityError, ATHMovilError)):
        PaymentService.refund(payment, Decimal("1"), idempotency_key="return-1")
    payment.refresh_from_db()
    assert not payment.is_refundable and not payment.refunds.exists()
    assert payment.operations.get(finished_at=None).amount == 1
    with pytest.raises(ValueError):
        PaymentService.refund(payment)
    assert athm_http.call_count == 3
    athm_http.side_effect = lookup
    op = payment.operations.get()
    with pytest.raises(ValueError):
        PaymentService.reconcile_refund(op, outcome="completed")
    provider["totalRefundedAmount"] = 1
    PaymentService.reconcile_refund(op, outcome="completed")
    payment.refresh_from_db()
    assert payment.refundable_amount == 2
    with pytest.raises(ValueError):
        PaymentService.refund(payment, Decimal("1"), idempotency_key="return-1")
    assert (
        sum(c.args[0].url.path.endswith("/refund") for c in athm_http.call_args_list)
        == 1
    )


def test_refund_never_submits_against_an_unverified_balance(provider, athm_http):
    payment = Payment.objects.create(
        ecommerce_id=provider["ecommerceId"],
        total=3,
        status="COMPLETED",
        reference_number=provider["referenceNumber"],
    )
    payment.refresh_from_db()
    for amount, key in [("1.005", "fraction"), ("1", None), ("4", "excess")]:
        with pytest.raises(ValueError):
            PaymentService.refund(payment, Decimal(amount), idempotency_key=key)

    lookup = athm_http.side_effect
    for rows in (
        [],
        [provider, provider],
        [
            {
                **provider,
                "referenceNumber": "999-" + provider["referenceNumber"].split("-")[1],
            }
        ],
        [{**provider, "referenceNumber": provider["referenceNumber"][-12:]}],
        [{**provider, "totalRefundedAmount": None}],
        [{**provider, "totalRefundedAmount": "0.001"}],
        [{**provider, "totalRefundedAmount": "-0.01"}],
        [{**provider, "totalRefundedAmount": 4}],
        [{**provider, "totalRefundedAmount": 1}],
    ):
        athm_http.side_effect = [
            httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {"ecommerceStatus": "COMPLETED", **provider},
                },
            ),
            httpx.Response(200, json=rows),
        ]
        with pytest.raises((ATHMovilError, ValueError)):
            PaymentService.refund(payment)
    athm_http.side_effect = lookup
    provider["referenceNumber"] = "different"
    with pytest.raises(ValueError):
        PaymentService.refund(payment)
    assert not payment.operations.exists() and not payment.refunds.exists()
    assert all(
        call.args[0].url.path.endswith(("/findPayment", "/searchTransaction"))
        for call in athm_http.call_args_list
    )
