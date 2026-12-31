import json
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from athm.exceptions import ATHMovilError

from django_athm.models import Payment, Refund
from django_athm.services import PaymentService

pytestmark = pytest.mark.django_db


def test_stale_poll_cannot_undo_completion(athm_http):
    stale = Payment.objects.create(ecommerce_id=uuid4(), total=3)
    athm_http.side_effect = [
        httpx.Response(
            200,
            json={
                "status": "success",
                "data": {"ecommerceId": pk, "ecommerceStatus": "CANCEL"},
            },
        )
        for pk in (str(uuid4()), str(stale.pk))
    ]
    assert PaymentService.sync_status(stale) == Payment.Status.OPEN
    Payment.objects.filter(pk=stale.pk).update(
        status="COMPLETED", reference_number="paid"
    )
    assert PaymentService.sync_status(stale) == Payment.Status.COMPLETED
    assert stale.reference_number == "paid"
    assert Payment.objects.get().is_successful


def test_partial_refund_uses_current_balance_and_remote_reference(athm_http):
    data = json.loads(
        (Path(__file__).parents[1] / "fixtures/refund_response.json").read_text()
    )
    ref = data["originalTransaction"]["referenceNumber"]
    payment = Payment.objects.create(
        ecommerce_id=uuid4(),
        status="COMPLETED",
        reference_number=ref,
        total=Decimal("1.50"),
    )
    data["refund"]["referenceNumber"] = "first"
    data["originalTransaction"]["total"] = 1.5
    first = httpx.Response(200, json={"status": "success", "data": data})
    data["refund"].update(
        referenceNumber="second", refundedAmount=0.5, date="1710000000000"
    )
    data["originalTransaction"]["totalRefundedAmount"] = 1.5
    second = httpx.Response(200, json={"status": "success", "data": data})
    data["originalTransaction"]["referenceNumber"] = "unrelated"
    mismatch = httpx.Response(200, json={"status": "success", "data": data})
    athm_http.side_effect = [first, mismatch, second]

    refund = PaymentService.refund(payment, Decimal("1"), "x" * 80)
    assert refund.reference_number == "first"
    assert refund.message == "x" * 50
    assert refund.transaction_date.utcoffset().total_seconds() == -4 * 3600
    with pytest.raises(ValueError, match="positive"):
        PaymentService.refund(payment, Decimal("0"))
    with pytest.raises(ValueError, match="exceeds"):
        PaymentService.refund(payment, Decimal("1"))
    with pytest.raises(ATHMovilError, match="did not confirm"):
        PaymentService.refund(payment)
    assert Payment.objects.get().refundable_amount == Decimal("0.50")
    assert Refund.objects.get() == refund
    remainder = PaymentService.refund(payment)
    assert remainder.amount == Decimal("0.50")
    assert json.loads(athm_http.call_args.args[0].content)["amount"] == "0.50"
    with pytest.raises(ValueError, match="not refundable"):
        PaymentService.refund(payment)
    assert Refund.objects.count() == 2
    assert athm_http.call_count == 3
    assert not Payment.objects.get().is_refundable
