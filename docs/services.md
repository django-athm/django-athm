# Services

High-level services for managing ATH Móvil payments. Import from `django_athm.services`.

## PaymentService

Use a transactional database with Django autocommit. Run payment operations outside `atomic()` so Django can record each attempt before contacting ATH Móvil. A database rollback cannot reverse a charge.

If you use `ATOMIC_REQUESTS`, apply [`non_atomic_requests`](https://docs.djangoproject.com/en/6.1/topics/db/transactions/) to custom payment views. The built-in views already use it.

Give each purchase a unique order ID. Django raises `PaymentConflict`, a subclass of `ValueError`, for duplicate keys or unresolved operations.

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

Poll with `PaymentService.sync_status(payment)`. Authorize only when the status is `CONFIRM`. Django checks the status and total with ATH Móvil again before submitting the charge.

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

To refund the remaining balance, omit the amount.

```python
refund = PaymentService.refund(payment)
```

To specify an amount, give each refund a unique key. Keep that key if you need to check the outcome.

```python
from decimal import Decimal

refund = PaymentService.refund(
    payment, Decimal("10.00"), idempotency_key="return-12345"
)
```

Reload the payment before approving another refund. Django checks the reference, original total and total refunded against the checkout and [ATH Business](https://github.com/evertec/athmovil-javascript-api#search). It locks the payment row and checks the balance again.

Use one system to issue refunds. A refund in another system can change the balance between the check and the request.

### Uncertain outcomes

A timeout, conflicting response or database error can leave the outcome unknown. Keep the original key and check for pending operations. The [payment API](https://github.com/evertec/ATHM-Payment-Button-API) does not guarantee that a retry is safe.

```python
from django_athm.models import Operation

pending = Operation.objects.filter(finished_at=None)
```

For authorization or cancellation, call `PaymentService.sync_status(payment)` or wait for a verified webhook confirming the final status. If you lost the response to an initiation request, check ATH Business before creating another order.

For a refund, check that the original worker has stopped. Confirm that specific refund in ATH Business. An unchanged balance alone cannot prove that ATH Móvil declined it.

Once ATH Business confirms the refund, record the outcome in a Django shell.

```python
op = pending.get(payment=payment, kind=Operation.Kind.REFUND)
PaymentService.reconcile_refund(op, outcome="completed")
```

Use `"declined"` only if ATH Business confirms the rejection. A new attempt requires fresh approval and a new key. If the records disagree, leave the operation pending.

Reconciliation checks both balances and records the outcome. It keeps the original key in use. It sends no refund request, creates no refund reference and emits no signal.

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
