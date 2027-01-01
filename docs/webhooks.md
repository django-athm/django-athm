# Webhooks

Anyone can send a webhook. Before marking a payment complete, Django checks the checkout ID, total, status and reference with [ATH Móvil](https://github.com/evertec/ATHM-Payment-Button-API). It also checks the [ATH Business transaction](https://github.com/evertec/athmovil-javascript-api#search). For refunds, Django reads the total refunded from ATH Business.

## Installing Webhooks

### Using Django Admin (Recommended)

The admin interface auto-detects your webhook URL from the current request:

1. Navigate to **Django Admin > Webhook Events**
2. Click **Install Webhooks**
3. Verify the auto-detected URL
4. Click **Submit**

### Using the Management Command

For automated deployments:

```bash
# Auto-detect from DJANGO_ATHM_WEBHOOK_URL setting
python manage.py install_webhook

# Or provide explicit URL
python manage.py install_webhook https://yourdomain.com/athm/webhook/
```

## Webhook URL Configuration

If URL auto-detection doesn't work (e.g., behind a reverse proxy), configure explicitly:

```python
DJANGO_ATHM_WEBHOOK_URL = "https://yourdomain.com/athm/webhook/"
```

## Idempotency

The first 32 hexadecimal characters of each digest identify a delivery. The processor normalizes transaction types and statuses before computing the digest.

| Event Type | Key Formula |
|------------|-------------|
| eCommerce events | `sha256(ecommerceId:status)` |
| Refunds | Digest of both references, daily ID, date and amount with the event type |
| Other | `sha256(transactionType:referenceNumber)` |

Identical deliveries share a database row. When both IDs are missing, the key uses the sorted JSON payload. An expiration without an order ID is recorded without changing any payment.

Django returns HTTP 200 for malformed requests and saves no key. If processing a stored event fails, Django rolls back the payment changes and returns HTTP 503.

Monitor unprocessed events. Evertec may not retry delivery. If a refund notice arrives before the payment, replay it in Django admin once the payment exists. A replay uses the stored payload. Django replaces that payload only after it verifies a corrected delivery.

The webhook accepts anonymous POST requests even when `LoginRequiredMiddleware` is enabled. The recorded IP is the direct peer reported by Django. Configure trusted proxy handling at the server if needed.

[Evertec's webhook specification](https://github.com/evertec/athmovil-webhooks) describes HTTPS delivery but provides no signature verification procedure. Verify the order, amount and payment status against merchant records before fulfillment.

## Custom Webhook Views

To add custom logic before or after webhook processing:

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
def my_webhook(request):
    # Apply any merchant-specific checks here.
    return process_webhook_request(request)
```

Register in `urls.py`:

```python
urlpatterns = [
    path("athm/custom-webhook/", my_webhook, name="custom_webhook"),
]
```

Then install this URL with ATH Móvil instead of the default.

## Event Types

| Event | Description |
|-------|-------------|
| `ecommerce_completed` | Payment successfully completed |
| `ecommerce_cancelled` | Customer cancelled in ATH Móvil app |
| `ecommerce_expired` | Payment session timed out |
| `refund` | Refund processed |
| `payment` | Non-ecommerce payment (ignored) |
| `donation` | Donation received (ignored) |
| `simulated` | Test event (ignored) |
