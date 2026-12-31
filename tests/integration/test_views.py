import json
from uuid import uuid4

import httpx
import pytest
from django.test import Client

from django_athm.models import Payment

pytestmark = pytest.mark.django_db
JSON = "application/json"


def test_checkout_is_bound_to_the_browser_session(
    athm_http, payment_completed_webhook_payload
):
    client = Client(enforce_csrf_checks=True)
    html = client.get("/testapp/").content.decode()
    csrf = html.split('data-athm-csrf-token="')[1].split('"')[0]
    order = {
        "total": "3.00",
        "phone_number": "787-555-1234",
        "items": [{"name": "Tip", "price": 3}],
    }
    initiate = "/athm/api/initiate/"
    assert client.post(initiate, order, content_type=JSON).status_code == 403
    client.defaults["HTTP_X_CSRFTOKEN"] = csrf
    pk = payment_completed_webhook_payload["ecommerceId"]
    ref = payment_completed_webhook_payload["referenceNumber"]
    athm_http.side_effect = [
        httpx.Response(200, json={"status": "success", "data": data})
        for data in [
            {"ecommerceId": pk, "auth_token": "secret"},
            {"ecommerceId": pk, "ecommerceStatus": "CONFIRM"},
            {"ecommerceId": pk, "ecommerceStatus": "COMPLETED", "referenceNumber": ref},
        ]
    ]
    response = client.post(initiate, order, content_type=JSON)
    assert response.json() == {"status": "OPEN", "ecommerce_id": pk}
    sent = json.loads(athm_http.call_args.args[0].content)
    assert sent["phoneNumber"] == "7875551234"
    assert sent["items"][0]["price"] == "3.00"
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
    response = client.post(
        "/athm/webhook/", payment_completed_webhook_payload, content_type=JSON
    )
    assert response.status_code == 200
    payment = Payment.objects.get()
    assert payment.net_amount + payment.fee == payment.total
    assert payment.client.phone_number == "7875551234"


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"total": "NaN"},
        {"total": "1.005"},
        {"total": 1501},
        {"total": 3, "tax": 0, "subtotal": 2},
        {"total": 3, "items": [{}]},
        {"total": 3, "phone_number": "bad"},
    ],
)
def test_invalid_orders_never_reach_ath(client, athm_http, payload):
    if isinstance(payload, dict):
        payload.setdefault("phone_number", "7875551234")
    response = client.post("/athm/api/initiate/", payload, content_type=JSON)
    assert response.status_code == 400
    athm_http.assert_not_called()
    assert not Payment.objects.exists()


def test_failed_authorization_preserves_confirmation_and_session(client, athm_http):
    payment = Payment.objects.create(
        ecommerce_id=uuid4(), total=3, status=Payment.Status.CONFIRM
    )
    pk = str(payment.pk)
    session = client.session
    key = f"athm_auth_{pk}"
    session[key] = "secret"
    session.save()
    data = {"ecommerce_id": pk}

    def success(result):
        return httpx.Response(200, json={"status": "success", "data": result})

    paid = {
        "ecommerceId": pk,
        "ecommerceStatus": "COMPLETED",
        "referenceNumber": "paid",
    }
    rejected = httpx.Response(
        200, json={"status": "error", "message": "sensitive upstream details"}
    )
    for action, upstream, status in [
        ("authorize", httpx.ReadTimeout("sensitive network details"), 503),
        ("authorize", success(None), 502),
        ("authorize", success({**paid, "ecommerceId": str(uuid4())}), 502),
        ("authorize", success({**paid, "total": "1.00"}), 502),
        ("cancel", rejected, 502),
    ]:
        athm_http.side_effect = [upstream]
        response = client.post(f"/athm/api/{action}/", data, content_type=JSON)
        assert response.status_code == status
        assert b"sensitive" not in response.content
        assert key in client.session
        payment.refresh_from_db()
        assert payment.status == Payment.Status.CONFIRM
        assert payment.reference_number is None
    athm_http.side_effect = [success("Cancelled")]
    assert client.post("/athm/api/cancel/", data, content_type=JSON).status_code == 200
    assert key not in client.session
    payment.refresh_from_db()
    assert payment.status == Payment.Status.CANCEL
