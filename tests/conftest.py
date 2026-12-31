import json
from pathlib import Path

import httpx
import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def payment_completed_webhook_payload():
    return json.loads((FIXTURES / "payment_completed_webhook.json").read_text())


@pytest.fixture
def refund_webhook_payload():
    return json.loads((FIXTURES / "refund_webhook.json").read_text())


@pytest.fixture(autouse=True)
def athm_http(mocker):
    return mocker.patch.object(
        httpx.Client, "send", side_effect=AssertionError("Unexpected network request")
    )


@pytest.fixture
def provider(athm_http, payment_completed_webhook_payload):
    row = {**payment_completed_webhook_payload, "phoneNumber": "(787) 555-1234"}

    def reply(request, **kwargs):
        history = {
            **row,
            "referenceNumber": row["referenceNumber"].removeprefix("11223344-"),
        }
        if request.method == "GET":
            return httpx.Response(200, json=[history])
        if request.url.path.endswith("/searchTransaction"):
            assert (
                json.loads(request.content)["referenceNumber"] == row["referenceNumber"]
            )
            return httpx.Response(200, json=[history])
        assert request.url.path.endswith("/findPayment")
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {"ecommerceStatus": row["status"], **row},
            },
        )

    athm_http.side_effect = reply
    return row
