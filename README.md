# django-athm

![Build Status](https://github.com/django-athm/django-athm/actions/workflows/test.yaml/badge.svg)
![readthedocs](https://app.readthedocs.org/projects/django-athm/badge/?version=latest)
[![codecov](https://codecov.io/github/django-athm/django-athm/graph/badge.svg?token=n1uO3iKBPG)](https://codecov.io/github/django-athm/django-athm)
![PyPI - Python Version](https://img.shields.io/pypi/pyversions/django-athm)
![PyPI - Django Version](https://img.shields.io/pypi/djversions/django-athm)
[![PyPI version](https://img.shields.io/pypi/v/django-athm.svg)](https://pypi.org/project/django-athm/)
[![Published on Django Packages](https://img.shields.io/badge/Published%20on-Django%20Packages-0c3c26)](https://djangopackages.org/packages/p/django-athm/)
[![Packaged with uv](https://img.shields.io/badge/package_manager-uv-blue.svg)](https://github.com/astral-sh/uv)
![License badge](https://img.shields.io/github/license/django-athm/django-athm.svg)

Django integration for ATH Móvil payments (Puerto Rico's mobile payment system).

_See this README in spanish: [README_ES.md](/README_ES.md)_

## Main Purpose

The checkout uses a server-signed order. Webhooks trigger verification against ATH Móvil before payment records change. Refunds require a matching merchant balance.

## Features

- **Webhook handling** with idempotency
- **Transaction persistence** with refunds and client records for complete audit trails
- **Read-only Django Admin** with refund actions and webhook management
- **Django signals** for payment lifecycle events (completed, cancelled, expired, refunded)
- **Transaction reconciliation** via the `athm_sync` management command
- **Optional payment button template tag** with zero-dependency JavaScript for quick integration

## Requirements

- Python 3.11 - 3.15
- Django 5.2.20 - 6.1

## Installation

```bash
pip install django-athm
```

Add to your `INSTALLED_APPS`:

```python
INSTALLED_APPS = [
    # ...
    "django_athm",
]
```

Set both tokens from the ATH Móvil Business app as environment variables. Read them in your Django settings.

```python
import os

DJANGO_ATHM_PUBLIC_TOKEN = os.environ["DJANGO_ATHM_PUBLIC_TOKEN"]
DJANGO_ATHM_PRIVATE_TOKEN = os.environ["DJANGO_ATHM_PRIVATE_TOKEN"]
```

Include the URLs:

```python
# urls.py
from django.urls import include, path

urlpatterns = [
    # ...
    path("athm/", include("django_athm.urls")),
]
```

Run migrations:

```bash
python manage.py migrate django_athm
```

The optional checkout button needs server-side sessions, CSRF protection and Django static files. Run `python manage.py collectstatic` when deploying. Use GNU gettext to compile translations when building from source.

**Before fulfilling an order**, verify its reference, status and total against ATH Móvil and your server-side order. Set a stable, unique `order_id` in the button configuration to prevent duplicate requests across page loads. Evertec documents no webhook signature, so a callback or redirect alone cannot prove payment.

## Quick Start (using bundled `templatetag`)

### 1. Create a view with payment configuration

```python
# views.py
from django.shortcuts import render

def checkout(request):
    athm_config = {
        "total": 25.00,
        "subtotal": 23.36,
        "tax": 1.64,
        "metadata_1": "order-123",
        "items": [
            {"name": "Widget", "price": 23.36, "quantity": 1}
        ],
        "success_url": "/order/complete/",
        "failure_url": "/order/failed/",
    }
    return render(request, "checkout.html", {"ATHM_CONFIG": athm_config})
```

### 2. Add the payment button to your template

```django
{% load django_athm %}

<h1>Checkout</h1>
{% athm_button ATHM_CONFIG %}
```

### 3. Handle payment completion with signals

```python
# signals.py
from django.dispatch import receiver
from django_athm.signals import payment_completed

@receiver(payment_completed)
def handle_payment_completed(sender, payment, **kwargs):
    # Update your order status, send confirmation email, etc.
    print(f"Payment {payment.reference_number} completed for ${payment.total}")
```

## Architecture

### Webhook-Driven Synchronization

A completion notice triggers a checkout lookup and a merchant transaction search. A refund notice refreshes the cumulative balance. See [payment operations and recovery](docs/services.md) before enabling refunds.

### Optional Modal Payment Flow

For quick integration, use the included template tag:

1. **Initiate**: User clicks button, backend creates payment via ATH Móvil API
2. **Confirm**: User confirms payment in ATH Móvil app
3. **Authorize**: Backend authorizes the confirmed payment
4. **Webhook**: ATH Móvil sends completion event with final details

```
User clicks    ->  Backend creates  ->  User confirms   ->  Backend authorizes  ->  Webhook received
ATH Móvil         payment (OPEN)        in app (CONFIRM)    payment (COMPLETED)     (final details)
button
```

You can also build your own payment UI and use only the webhook synchronization features.

## Webhooks

### Installing Webhooks

**Recommended: Use Django Admin** (auto-detects your webhook URL):

1. Navigate to **ATH Móvil Webhook Events** in the admin
2. Click **Install Webhooks** button
3. Verify the auto-detected URL (edit if needed)
4. Click submit to register with ATH Móvil

**Alternative: Management command**

```bash
# Auto-detect from DJANGO_ATHM_WEBHOOK_URL setting
python manage.py install_webhook

# Or provide explicit URL
python manage.py install_webhook https://yourdomain.com/athm/webhook/
```

### Transaction Reconciliation

Reconcile local records with ATH Movil's Transaction Report API to recover missed webhooks or backfill historical data:

```bash
# Sync transactions for a date range
python manage.py athm_sync --from-date 2025-01-01 --to-date 2025-01-31

# Preview changes without modifying database
python manage.py athm_sync --from-date 2025-01-01 --to-date 2025-01-31 --dry-run
```

### Webhook Idempotency

All webhooks are processed idempotently using deterministic keys based on the event payload. Duplicate events are automatically detected and ignored.

### Custom Webhook Views

If you need custom logic before/after webhook processing:

```python
from django.contrib.auth.decorators import login_not_required
from django.db import transaction
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django_athm.views import process_webhook_request

@transaction.non_atomic_requests
@login_not_required
@csrf_exempt
@require_POST
def my_custom_webhook(request):
    # Pre-processing (logging, rate limiting, etc.)
    log_webhook(request)

    # Call django-athm handler (maintains idempotency)
    response = process_webhook_request(request)

    # Post-processing (notifications, analytics, etc.)
    notify_team()

    return response
```

## Django Admin

The package provides a read-only admin interface:

- **Payments**: View all transactions, filter by status/date, bulk refund action
- **Refunds**: View refund records
- **Clients**: View customer records linked by phone number
- **Webhook Events**: View webhook history, reprocess failed events, install webhooks

All models are read-only to preserve data integrity - payments can only be refunded, not edited.

## Optional Template Tag Configuration

The `athm_button` template tag is **optional** - you can build your own payment UI and use only the webhook features.

```python
athm_config = {
    # Required
    "total": 25.00,              # Payment amount (1.00 - 1500.00)

    # Optional
    "subtotal": 23.36,           # Subtotal for display
    "tax": 1.64,                 # Tax amount
    "metadata_1": "order-123",   # Custom field (max 40 chars)
    "metadata_2": "customer-456",# Custom field (max 40 chars)
    "items": [...],              # List of item objects
    "theme": "btn",              # Button theme: btn, btn-dark, btn-light
    "lang": "es",                # Language: es, en
    "success_url": "/thanks/",   # Redirect on success (adds ?reference_number=...&ecommerce_id=...)
    "failure_url": "/failed/",   # Redirect on failure
}
```

## Signals

Subscribe to payment lifecycle events:

```python
from django_athm.signals import (
    payment_completed,  # Payment successful (webhook)
    payment_cancelled,  # Payment cancelled (webhook)
    payment_expired,    # Payment expired (webhook)
    refund_sent,        # Refund confirmed by the API
)
```

## Development Setup

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and GNU gettext. The fast suite uses SQLite.

```bash
uv sync --locked
uv audit --locked
uv run --locked python manage.py compilemessages -i .venv
uv run --locked pytest
uv run --locked ruff check
uv run --locked ruff format --check
```

For coverage with Chromium and PostgreSQL, configure a local test connection with permission to create databases. The tests simulate ATH Móvil responses.

```bash
uv sync --locked --group browser --group postgres
uv run --no-sync playwright install --only-shell chromium
ATHM_TEST_POSTGRES=1 uv run --no-sync pytest --cov
```

## Legal

This project is **not** affiliated with or endorsed by [Evertec, Inc.](https://www.evertecinc.com/) or [ATH Móvil](https://ath.business/).

## Dependencies

- [athm-python](https://github.com/django-athm/athm-python) - ATH Móvil API client

## References

- [ATH Móvil Business API Documentation](https://github.com/evertec/ATHM-Payment-Button-API)
- [ATH Móvil Business Webhooks Documentation](https://github.com/evertec/athmovil-webhooks)

## Feedback

Have suggestions or ideas for improving `django-athm`? We'd love to hear from you! [Submit feedback](https://github.com/django-athm/django-athm/issues/new?template=feedback.yml).

## License

MIT License - see [LICENSE](LICENSE) for details.
