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
