# Services

High-level services for managing ATH Móvil payments. Import from `django_athm.services`.

## PaymentService

Use a transactional database and Django autocommit. Call initiation, authorization, cancellation and refund outside `atomic()`. With `ATOMIC_REQUESTS`, decorate custom views with [`non_atomic_requests`](https://docs.djangoproject.com/en/6.1/topics/db/transactions/). The built-in views already do this. Each operation commits its reservation before the provider request. Rolling back a database transaction cannot undo a charge.

Use a unique order ID per purchase. A duplicate key or unresolved operation raises `PaymentConflict` (a `ValueError`).

### initiate()

Create a new payment.

```python
from decimal import Decimal
from django_athm.services import PaymentService

payment, auth_token = PaymentService.initiate(
    order_id=str(order.pk),
    total=Decimal("25.00"),
    phone_number="7871234567",
    subtotal=Decimal("24.00"),
    tax=Decimal("1.00"),
    metadata_1="Order #12345",
    metadata_2="Customer reference",
    items=[
        {
            "name": "Widget",
            "description": "A useful widget",
            "quantity": 1,
            "price": "24.00",
            "tax": "1.00",
        }
    ],
)
```

**Returns**: Tuple of (`Payment`, `auth_token`)

### find_status()

Check payment status with ATH Móvil.

```python
status = PaymentService.find_status(ecommerce_id)
```

**Returns**: Status string (`OPEN`, `CONFIRM`, `COMPLETED`, etc.)

### authorize()

First call `sync_status(payment)` until the local payment reaches `CONFIRM`. Authorization checks the current provider status and amount again before submission.

```python
reference_number = PaymentService.authorize(ecommerce_id, auth_token, expected_total=order.total)
```

**Returns**: Reference number string

### cancel()

Cancel a pending payment.

```python
PaymentService.cancel(ecommerce_id)
```

### update_phone_number()

Update phone number for a pending payment.

```python
PaymentService.update_phone_number(
    ecommerce_id=uuid,
    phone_number="7871234567",
    auth_token=auth_token,
)
```

### refund()

Use one of the following calls. The default refunds the entire remaining balance. An explicit amount requires a stable key per refund on that payment.

```python
from decimal import Decimal

refund = PaymentService.refund(payment)
```

```python
refund = PaymentService.refund(
    payment, Decimal("10.00"), idempotency_key="return-12345"
)
```

Reload the payment before approving another refund. Django verifies the checkout, reference, original total and cumulative balance against [merchant search](https://github.com/evertec/athmovil-javascript-api#search). It checks the approved balance again under a row lock. An external refund can still race between the lookup and submission. Coordinate refunds through one system.

### Uncertain outcomes

A timeout, contradictory response or failed local write can leave a submitted operation unresolved. Keep the original key. The [payment API](https://github.com/evertec/ATHM-Payment-Button-API) documents no guarantee that repeating a request is safe.

```python
from django_athm.models import Operation

pending = Operation.objects.filter(finished_at=None)
```

For authorization or cancellation, use `PaymentService.sync_status(payment)` or wait for a verified terminal webhook. For lost initiation responses, investigate the request with ATH Business before creating another order.

For refunds, first confirm the **specific operation** with ATH Business and ensure the original worker has stopped. An unchanged balance alone cannot prove rejection. Only after independent confirmation, record the outcome in a trusted Django shell.

```python
op = pending.get(payment=payment, kind=Operation.Kind.REFUND)
PaymentService.reconcile_refund(op, outcome="completed")
```

Use `"declined"` only for a definitive rejection. Reconciliation checks both provider balances, retains the used key and records the outcome without submitting a refund. It does not invent a refund reference or send a signal. A new attempt after a confirmed rejection requires fresh approval and a new key. If records disagree, leave the hold in place.

### sync_status()

Check remote status and update local payment if changed.

```python
from django_athm.models import Payment

payment = Payment.objects.get(ecommerce_id=uuid)
current_status = PaymentService.sync_status(payment)
```

**Returns**: Current status string

### fetch_transaction_report()

Fetch transaction report from ATH Móvil API.

```python
transactions = PaymentService.fetch_transaction_report(
    from_date="2025-01-01 00:00:00",
    to_date="2025-01-31 23:59:59",
)

for txn in transactions:
    print(f"{txn['referenceNumber']}: ${txn['total']}")
```

**Returns**: List of transaction dicts

The `athm_sync` command uses the same SDK report endpoint and consumes typed transaction records directly.

## WebhookProcessor

Handles webhook events with idempotency and ACID guarantees.

### store_event()

Store a webhook event with idempotency key.

```python
from django_athm.services import WebhookProcessor

event, created = WebhookProcessor.store_event(payload, remote_ip)
```

**Returns**: Tuple of (`WebhookEvent`, `created` bool)

### process()

Process a validated webhook event. Safe to call multiple times due to idempotency.

```python
WebhookProcessor.process(event)
```

A corrected incoming delivery can replace an unprocessed payload only after verification succeeds.

## ClientService

Manages customer records.

### get_or_update()

Get or create a client by phone number, updating name/email if provided.

```python
from django_athm.services import ClientService

client = ClientService.get_or_update(
    phone_number="7871234567",
    name="John Doe",
    email="john@example.com"
)
```

**Returns**: `Client` instance or `None` if phone number is empty
