from uuid import uuid4

import httpx
import pytest

from django_athm.models import Payment
from django_athm.services import PaymentService

pytestmark = pytest.mark.django_db


def test_stale_poll_cannot_undo_completion(athm_http):
    stale = Payment.objects.create(ecommerce_id=uuid4(), total=3)
    athm_http.side_effect = [
        httpx.Response(
            200,
            json={
                "status": "success",
                "data": {"ecommerceId": pk, "ecommerceStatus": "CANCEL", "total": 3},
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
