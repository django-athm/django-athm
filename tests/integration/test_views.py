import json
from uuid import uuid4

import httpx
import pytest
from django.core.checks import Tags, run_checks
from django.test import Client

from django_athm.models import Payment

pytestmark = pytest.mark.django_db
JSON = "application/json"


def bind_checkout(client, pk):
    session = client.session
    key = f"athm_auth_{pk}"
    session[key] = "secret"
    session.save()
    return key


def test_deploy_check_warns_when_checkout_tokens_would_reach_the_browser(settings):
    def warnings():
        checks = run_checks(tags=[Tags.security], include_deployment_checks=True)
        return {issue.id for issue in checks}

    assert "django_athm.W001" not in warnings()
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    assert "django_athm.W001" in warnings()


def test_stale_checkout_links_cannot_reach_the_provider(client, athm_http):
    pk = str(uuid4())
    bind_checkout(client, pk)
    for key, status in [("invalid", 400), (pk, 404)]:
        data = {"ecommerce_id": key}
        assert client.get("/athm/api/status/", data).status_code == status
        assert (
            client.post("/athm/api/cancel/", data, content_type=JSON).status_code
            == status
        )
    athm_http.assert_not_called()


def test_checkout_is_bound_to_the_browser_session(
    athm_http, payment_completed_webhook_payload
):
    client = Client(enforce_csrf_checks=True)
    html = client.get("/testapp/").content.decode()
    csrf = html.split('data-athm-csrf-token="')[1].split('"')[0]
    order = {
        "checkout": html.split('data-athm-checkout="')[1].split('"')[0],
        "phone_number": "787-555-1234",
    }
    initiate = "/athm/api/initiate/"
    assert client.post(initiate, order, content_type=JSON).status_code == 403
    client.defaults["HTTP_X_CSRFTOKEN"] = csrf
    for invalid in (
        {**order, "total": "1"},
        {**order, "checkout": order["checkout"] + "x"},
        {**order, "phone_number": "bad"},
    ):
        assert client.post(initiate, invalid, content_type=JSON).status_code == 400
    assert Client().post(initiate, order, content_type=JSON).status_code == 400
    athm_http.assert_not_called()
    pk = payment_completed_webhook_payload["ecommerceId"]
    ref = payment_completed_webhook_payload["referenceNumber"]
    athm_http.side_effect = [
        httpx.Response(200, json={"status": "success", "data": data})
        for data in [
            {"ecommerceId": pk, "auth_token": "secret"},
            {"ecommerceId": pk, "ecommerceStatus": "CONFIRM", "total": 25},
            {"ecommerceId": pk, "ecommerceStatus": "CONFIRM", "total": 25},
            {
                "ecommerceId": pk,
                "ecommerceStatus": "COMPLETED",
                "referenceNumber": ref,
                "total": 25,
            },
        ]
    ]
    response = client.post(initiate, order, content_type=JSON)
    assert response.json() == {"status": "OPEN", "ecommerce_id": pk}
    sent = json.loads(athm_http.call_args.args[0].content)
    assert sent["phoneNumber"] == "7875551234"
    assert sent["items"][0]["price"] == "24.00"
    assert sent["total"] == "25.00"
    assert client.post(initiate, order, content_type=JSON).status_code == 409
    data = {"ecommerce_id": pk}
    for action in ("authorize", "cancel"):
        assert (
            Client().post(f"/athm/api/{action}/", data, content_type=JSON).status_code
            == 400
        )
    assert (
        client.post("/athm/api/authorize/", data, content_type=JSON).status_code == 409
    )
    assert athm_http.call_count == 1
    response = client.get("/athm/api/status/", data)
    assert response.json()["status"] == "CONFIRM"
    assert "no-store" in response["Cache-Control"]
    response = client.post("/athm/api/authorize/", data, content_type=JSON)
    assert response.json() == {"status": "COMPLETED", "reference_number": ref}
    assert athm_http.call_args.args[0].headers["Authorization"] == "Bearer secret"
    assert f"athm_auth_{pk}" not in client.session
    assert Payment.objects.get().is_successful

    assert Client().get("/athm/api/status/", data).status_code == 404


def test_invalid_confirmation_cannot_authorize_and_lost_response_can_reconcile(
    client, athm_http
):
    payment = Payment.objects.create(ecommerce_id=uuid4(), total=3)
    pk = str(payment.pk)
    bind_checkout(client, pk)
    data = {"ecommerce_id": pk}
    confirmed = {"ecommerceId": pk, "ecommerceStatus": "CONFIRM", "total": 3}
    paid = {**confirmed, "ecommerceStatus": "COMPLETED", "referenceNumber": "paid"}

    def success(result):
        return httpx.Response(200, json={"status": "success", "data": result})

    athm_http.side_effect = [
        success({**confirmed, "total": 1}),
        success(confirmed),
        success(confirmed),
        httpx.ReadTimeout("sensitive network details"),
        success(paid),
    ]
    assert client.get("/athm/api/status/", data).json()["status"] == "OPEN"
    assert (
        client.post("/athm/api/authorize/", data, content_type=JSON).status_code == 409
    )
    assert client.get("/athm/api/status/", data).json()["status"] == "CONFIRM"
    response = client.post("/athm/api/authorize/", data, content_type=JSON)
    assert response.status_code == 503 and b"sensitive" not in response.content
    for action in ("authorize", "cancel"):
        assert (
            client.post(f"/athm/api/{action}/", data, content_type=JSON).status_code
            == 409
        )
    assert client.get("/athm/api/status/", data).json() == {
        "status": "COMPLETED",
        "reference_number": "paid",
    }
    assert not payment.operations.filter(finished_at=None).exists()
    assert athm_http.call_count == 5


def test_unverified_results_keep_the_checkout_blocked(client, athm_http):
    for action, status, fields in [
        ("authorize", "success", {}),
        ("authorize", "success", {"total": 1}),
        ("authorize", "failed", {"total": 3}),
        ("cancel", "failed", "Payment Cancelled."),
    ]:
        payment = Payment.objects.create(
            ecommerce_id=uuid4(), total=3, status="CONFIRM"
        )
        pk = str(payment.pk)
        key = bind_checkout(client, pk)
        result = (
            fields
            if action == "cancel"
            else {
                "ecommerceId": pk,
                "ecommerceStatus": "COMPLETED",
                "referenceNumber": "paid",
                **fields,
            }
        )
        responses = [httpx.Response(200, json={"status": status, "data": result})]
        if action == "authorize":
            responses.insert(
                0,
                httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "data": {
                            "ecommerceId": pk,
                            "total": 3,
                            "ecommerceStatus": "CONFIRM",
                        },
                    },
                ),
            )
        athm_http.side_effect = responses
        for expected in (502, 409):
            assert (
                client.post(
                    f"/athm/api/{action}/", {"ecommerce_id": pk}, content_type=JSON
                ).status_code
                == expected
            )
        assert key in client.session
        payment.refresh_from_db()
        assert payment.status == "CONFIRM" and not payment.reference_number


@pytest.mark.parametrize(
    ("action", "terminal", "expected"),
    [
        ("cancel", "COMPLETED", 409),
        ("authorize", "COMPLETED", 502),
        ("cancel", "EXPIRED", 200),
    ],
)
def test_concurrent_webhook_cannot_be_overwritten(
    client,
    athm_http,
    provider,
    payment_completed_webhook_payload,
    action,
    terminal,
    expected,
):
    pk = provider["ecommerceId"]
    Payment.objects.create(ecommerce_id=pk, total=3, status="CONFIRM")
    bind_checkout(client, pk)
    lookup = athm_http.side_effect
    provider["status"] = "CONFIRM"

    def reply(request, **kwargs):
        if not request.url.path.endswith(("/cancel", "/authorization")):
            return lookup(request)
        provider["status"] = "CANCEL" if terminal == "EXPIRED" else terminal
        response = Client().post(
            "/athm/webhook/",
            {**payment_completed_webhook_payload, "status": terminal},
            content_type=JSON,
        )
        assert response.status_code == 200
        data = (
            "Payment Cancelled."
            if action == "cancel"
            else {
                "ecommerceId": pk,
                "ecommerceStatus": "COMPLETED",
                "total": 3,
                "referenceNumber": "conflict",
            }
        )
        return httpx.Response(200, json={"status": "success", "data": data})

    athm_http.side_effect = reply
    data = {"ecommerce_id": pk}
    assert (
        client.post(f"/athm/api/{action}/", data, content_type=JSON).status_code
        == expected
    )
    assert client.get("/athm/api/status/", data).json() == {
        "status": terminal,
        "reference_number": provider["referenceNumber"]
        if terminal == "COMPLETED"
        else None,
    }


def test_recheck_before_authorization_allows_cancellation_but_no_charge(
    client, athm_http
):
    pk = str(uuid4())
    payment = Payment.objects.create(ecommerce_id=pk, status="CONFIRM", total=3)
    key = bind_checkout(client, pk)
    data = {"ecommerce_id": pk}
    athm_http.side_effect = [
        httpx.Response(200, json={"status": "success", "data": result})
        for result in (
            {"ecommerceId": pk, "ecommerceStatus": "CONFIRM", "total": 1},
            "Payment Cancelled.",
        )
    ]
    assert (
        client.post("/athm/api/authorize/", data, content_type=JSON).status_code == 409
    )
    assert not payment.operations.exists()
    assert client.post("/athm/api/cancel/", data, content_type=JSON).status_code == 200
    assert key not in client.session
    assert client.get("/athm/api/status/", data).json()["status"] == "CANCEL"
    assert (
        client.post("/athm/api/authorize/", data, content_type=JSON).status_code == 400
    )
    assert [
        call.args[0].url.path.split("/")[-1] for call in athm_http.call_args_list
    ] == ["findPayment", "cancel"]


def test_already_paid_checkout_cannot_be_charged_or_cancelled(
    client, athm_http, provider
):
    pk = provider["ecommerceId"]
    Payment.objects.create(ecommerce_id=pk, status="CONFIRM", total=provider["total"])
    bind_checkout(client, pk)
    data = {"ecommerce_id": pk}
    for action in ("authorize", "cancel"):
        assert (
            client.post(f"/athm/api/{action}/", data, content_type=JSON).status_code
            == 409
        )
    assert client.get("/athm/api/status/", data).json() == {
        "status": "COMPLETED",
        "reference_number": provider["referenceNumber"],
    }
    athm_http.assert_called_once()
    assert athm_http.call_args.args[0].url.path.endswith("/findPayment")
