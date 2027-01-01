# Django Admin

django-athm includes a read-only admin interface for viewing transactions and managing webhooks.

## Accessing the Admin

The admin views are automatically registered. Access at `/admin/django_athm/`.

Grant staff `django_athm.change_payment` for refunds and `django_athm.change_webhookevent` to replay events or register a webhook destination. View permission alone allows inspection. Direct edits remain disabled.

## Payments

View and search payment records.

**List display**: ecommerce_id, reference_number, status, total, refunded amount, date, customer

**Filters**: status, created_at, transaction_date

**Search**: reference_number, ecommerce_id, business_name, customer info, metadata

### Issue a refund

1. Select the payments to refund.
2. Choose **Refund the remaining balance on selected payments**.
3. Check each reference and the amount still available to refund. Confirm within five minutes.

Only the reviewer can confirm the refunds. If the selection, references, totals or balances change, review the payments again.

Django processes each refund separately. Check [unconfirmed refunds](services.md#uncertain-outcomes) in ATH Business before retrying.

## Refunds

View refund records linked to payments.

**List display**: reference_number, payment link, amount, status, date, customer

**Filters**: status, transaction_date, created_at

**Search**: reference_number, payment reference_number, customer info

## Webhook Events

View and manage webhook events received from ATH Móvil.

**List display**: id, event_type, processed status, payment link, refund link, remote_ip, date

**Filters**: event_type, processed, created_at

**Search**: id, payment info, refund info, remote_ip, idempotency_key

### Installing Webhooks

1. Navigate to **Webhook Events** in the admin
2. Click **Install Webhooks** button
3. Verify the auto-detected URL
4. Click **Submit**

### Reprocessing Events

To reprocess failed webhook events:

1. Select events with the checkbox
2. Choose **Reprocess selected events** from the action dropdown
3. Confirm

!!! note
    Successfully processed events cannot be reprocessed due to idempotency.

## Clients

View customer records identified by phone number.

**List display**: phone_number, name, email, payment count, refund count, date

**Filters**: created_at, updated_at

**Search**: phone_number, name, email

Client records show the total number of payments and refunds for each customer.
