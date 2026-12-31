from uuid import uuid4

import httpx
import pytest

from django_athm.models import Payment

playwright = pytest.importorskip("playwright.sync_api")


def test_mobile_checkout(live_server, athm_http):
    pk = str(uuid4())
    athm_http.side_effect = [
        httpx.Response(200, json={"status": "success", "data": data})
        for data in [
            {"ecommerceId": pk, "auth_token": "private"},
            {"ecommerceId": pk, "ecommerceStatus": "CONFIRM", "total": 25},
            {"ecommerceId": pk, "ecommerceStatus": "CONFIRM", "total": 25},
            {
                "ecommerceId": pk,
                "ecommerceStatus": "COMPLETED",
                "referenceNumber": "paid-25",
                "total": 25,
            },
        ]
    ]
    with playwright.sync_playwright() as api:
        browser = api.chromium.launch()
        page = browser.new_page(viewport={"width": 380, "height": 780})
        page.goto(live_server.url + "/testapp/")
        page.get_by_role("button", name="Transacción ATH Móvil").click()
        page.get_by_role("textbox").fill("787-555-1234")
        page.get_by_role("button", name="Continuar").click()
        page.get_by_text("paid-25").wait_for(timeout=15000)
        browser.close()

    assert [
        call.args[0].url.path.split("/")[-1] for call in athm_http.call_args_list
    ] == ["payment", "findPayment", "findPayment", "authorization"]
    payment = Payment.objects.get(pk=pk)
    assert payment.is_successful and payment.total == 25
    assert payment.reference_number == "paid-25"
