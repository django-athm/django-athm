# Reconciliation

The `athm_sync` management command reconciles local payment records with ATH Móvil's Transaction Report API.

## When to Use

- Recover missed webhooks
- Backfill historical transaction data
- Audit local records against ATH Móvil
- Initial data import when setting up django-athm

## Usage

```bash
python manage.py athm_sync --from-date 2025-01-01 --to-date 2025-01-31
```

### Arguments

| Argument | Required | Description |
|----------|----------|-------------|
| `--from-date` | Yes | Start date (YYYY-MM-DD) |
| `--to-date` | Yes | End date (YYYY-MM-DD) |
| `--dry-run` | No | Preview changes without modifying database |

## Dry Run Mode

Preview what would be created or updated:

```bash
python manage.py athm_sync --from-date 2025-01-01 --to-date 2025-01-31 --dry-run
```

## What It Does

1. Fetches all transactions from ATH Móvil for the date range
2. Filters to eCommerce COMPLETED transactions only
3. For each transaction:
   - **New payment**: Creates `Payment` record
   - **Existing payment**: Updates missing fields (fee, net_amount, customer info)
   - **Complete payment**: Skips (already synced)
4. Creates/updates `Client` records based on phone numbers

The command treats the date range as inclusive merchant-local days. Naive transaction timestamps use Puerto Rico time (UTC−04:00). ATH Business can return the 32 hexadecimal digits after the numeric checkout prefix. Django accepts that exact ID or the full checkout reference. A different prefix, a partial suffix or an ambiguous match fails verification. Refund requests always use the stored checkout reference. New records receive a temporary local UUID because the report lacks a checkout ID. These `report_only` records cannot be refunded. A verified checkout with the same reference and total replaces the temporary row. Keep application foreign keys on the real checkout.

If a total conflicts with an existing payment, the row is left unchanged. The command continues processing other rows and exits with an error so scheduled jobs can detect the failure.

## Example Output

```
Fetched 47 transactions
Created: 3
Updated: 5
Skipped: 34
```

## Scheduling Periodic Sync

For production, schedule daily sync via cron or task queue:

```bash
# Cron example: sync yesterday's transactions at 6 AM
0 6 * * * cd /path/to/project && python manage.py athm_sync \
    --from-date $(date -d "yesterday" +\%Y-\%m-\%d) \
    --to-date $(date -d "yesterday" +\%Y-\%m-\%d)
```

!!! note
    A report can raise the known refunded balance. It never clears an unresolved refund. See [reconciliation after a timeout](services.md#uncertain-outcomes).
