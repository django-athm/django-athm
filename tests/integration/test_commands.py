import json
from decimal import Decimal
from io import StringIO
from pathlib import Path

import httpx
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from django_athm.models import Client, Payment
from django_athm.services import PaymentService


def test_install_webhook_uses_configured_https_url(settings, athm_http):
    with pytest.raises(CommandError, match="DJANGO_ATHM_WEBHOOK_URL"):
        call_command("install_webhook")
    settings.DJANGO_ATHM_WEBHOOK_URL = "https://example.com/athm/webhook/"
    with pytest.raises(CommandError):
        call_command("install_webhook", "http://example.com/")
    athm_http.assert_not_called()
    athm_http.side_effect = [
        httpx.Response(200, json={"status": "error", "message": "rejected"}),
        httpx.Response(200, json={"status": "success"}),
    ]
    with pytest.raises(CommandError, match="Failed"):
        call_command("install_webhook")
    call_command("install_webhook")
    payload = json.loads(athm_http.call_args.args[0].content)
    assert payload["listenerURL"] == settings.DJANGO_ATHM_WEBHOOK_URL
    assert payload["refundSentEvent"] and payload["ecommercePaymentReceivedEvent"]


@pytest.mark.django_db
def test_sync_rejects_invalid_ranges_and_reports_provider_failure(athm_http):
    for start in ("not-a-date", "2021-07-09"):
        with pytest.raises(CommandError):
            call_command("athm_sync", from_date=start, to_date="2021-07-08")
    athm_http.assert_not_called()
    athm_http.side_effect = [
        httpx.Response(401, json={"status": "error", "message": "denied"})
    ]
    with pytest.raises(CommandError, match="Failed to fetch"):
        call_command("athm_sync", from_date="2021-07-08", to_date="2021-07-08")
    assert not Payment.objects.exists()


@pytest.mark.django_db
def test_report_round_trip(athm_http):
    rows = json.loads(
        (Path(__file__).parents[1] / "fixtures/report_response.json").read_text()
    )
    rows.append({**rows[0], "transactionType": "refund", "referenceNumber": "ignored"})
    athm_http.side_effect = lambda request, **kwargs: httpx.Response(200, json=rows)
    args = ("athm_sync", "--from-date", "2021-07-08", "--to-date", "2021-07-08")
    report = PaymentService.fetch_transaction_report(
        "2021-07-08 00:00:00", "2021-07-08 23:59:59"
    )
    assert report[1]["referenceNumber"] == rows[1]["referenceNumber"]
    assert Decimal(report[0]["totalRefundAmount"]) == 1
    call_command(*args, "--dry-run")
    assert not Payment.objects.exists()
    assert not Client.objects.exists()
    request = athm_http.call_args.args[0]
    assert request.method == "GET"
    assert json.loads(request.content)["toDate"] == "2021-07-08 23:59:59"

    call_command(*args)
    first = Payment.objects.get(reference_number=rows[0]["referenceNumber"])
    assert first.total_refunded_amount == first.total == 1
    assert first.daily_transaction_id == "35"
    assert first.transaction_date.hour == 4
    assert Payment.objects.get(reference_number=rows[1]["referenceNumber"]).total == 5
    assert Client.objects.count() == 1

    rows[0]["fee"] = 0.25
    rows[0].pop("totalRefundAmount")
    call_command(*args)
    first.refresh_from_db()
    assert first.fee == Decimal("0.25")
    assert not first.is_refundable
    out = StringIO()
    call_command(*args, stdout=out)
    assert "Skipped: 2" in out.getvalue()
    assert Payment.objects.count() == 2

    rows[0]["total"] = 42
    with pytest.raises(CommandError, match="reconcile 1"):
        call_command(*args)
    first.refresh_from_db()
    assert first.total == 1
