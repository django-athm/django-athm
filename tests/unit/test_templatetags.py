from decimal import Decimal

from django.contrib.staticfiles import finders
from django.template import RequestContext, Template


def test_multiple_checkouts_escape_customer_data_and_isolate_language(rf):
    request = rf.get("/")
    request.session = {}
    template = Template(
        "{% load django_athm %}{% athm_button first %}{% athm_button second %}"
    )
    unsafe = '"><script>alert(1)</script>'
    html = template.render(
        RequestContext(
            request,
            {
                "first": {
                    "total": "12.50",
                    "lang": unsafe,
                    "theme": unsafe,
                    "metadata_1": unsafe,
                    "items": [{"name": unsafe, "price": Decimal("12.50")}],
                },
                "second": {"total": "1.00", "lang": "en", "theme": "btn-dark"},
            },
        )
    )
    assert unsafe not in html
    assert html.count('data-athm-checkout="') == 2
    assert "El pago fue cancelado." in html and "Payment was cancelled." in html
    assert 'class="athm-container athm-theme-btn"' in html
    assert "athm-theme-btn-dark" in html
    assert "<script>" not in html
    for asset in ("django_athm/button.js", "django_athm/button.css"):
        assert asset in html and finders.find(asset)
