# Installation

## Install the Package

```bash
pip install django-athm
```

## Configure Django Settings

Add the package to `INSTALLED_APPS` and configure your ATH Móvil tokens:

```python
import os

INSTALLED_APPS = [
    # ...
    "django_athm",
]

DJANGO_ATHM_PUBLIC_TOKEN = os.environ["DJANGO_ATHM_PUBLIC_TOKEN"]
DJANGO_ATHM_PRIVATE_TOKEN = os.environ["DJANGO_ATHM_PRIVATE_TOKEN"]
```

Find your tokens in the ATH Móvil Business app under **Settings > Development > API Keys**.

!!! warning
    Never commit tokens to version control. Use environment variables or a secrets manager.

## Checkout deployment

The optional button uses Django sessions, CSRF middleware and static files. Use a server-side session backend. Signed cookie sessions expose the authorization token to the browser. Run `python manage.py check --deploy` against your production settings to check for this configuration.

Enable `django.contrib.staticfiles`, set `STATIC_URL`, run `python manage.py collectstatic` and serve the collected assets. Allow the static origin in your Content Security Policy for scripts and styles. The button uses an external JavaScript module and a native HTML dialog.

Use a database with row locking, such as PostgreSQL, when processing concurrent payments and refunds. SQLite does not enforce `select_for_update()`.

## Add URL Configuration

Include the URL patterns in your root `urls.py`:

```python
from django.urls import include, path

urlpatterns = [
    # ...
    path("athm/", include("django_athm.urls")),
]
```

This exposes:

- `/athm/webhook/` - Webhook endpoint for ATH Móvil events
- `/athm/api/` - Payment API endpoints (used by the template tag)

## Run Migrations

Create the database tables:

```bash
python manage.py migrate django_athm
```

## Upgrading from 1.x

Drain old workers before enabling the new checkout. Apply migration `0003_payment_operations` and deploy the matching templates and static files together. Old unsigned initiation payloads will be rejected. [Custom integrations](services.md) need an order ID for initiation and a stable key for each partial refund.

The migration cannot identify requests that timed out before the operation log existed. Reconcile those against ATH Business first. It also cannot distinguish legacy report-generated IDs from real checkouts. Verify any conflicting reference with the merchant before correcting historical records. Never mark an actual checkout as a temporary report entry.

## Install Webhook URL

Register your webhook URL with ATH Móvil. See [Webhooks](webhooks.md) for details.

## Verify Installation

Check that the admin interface is accessible at `/admin/django_athm/`.
