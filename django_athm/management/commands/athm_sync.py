import logging
import uuid
from collections import Counter
from datetime import datetime

from athm.models import TransactionRecord
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from django_athm.models import Payment
from django_athm.services import ClientService, PaymentService
from django_athm.services.payment_service import validate_balance
from django_athm.utils import reference_query, transaction_time

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        "Reconcile completed eCommerce payments with the ATH Móvil transaction report"
    )

    def add_arguments(self, parser):
        parser.add_argument("--from-date", required=True, metavar="YYYY-MM-DD")
        parser.add_argument("--to-date", required=True, metavar="YYYY-MM-DD")
        parser.add_argument(
            "--dry-run", action="store_true", help="Preview without saving"
        )

    def handle(self, *args, **options):
        try:
            start = datetime.strptime(options["from_date"], "%Y-%m-%d")
            end = datetime.strptime(options["to_date"], "%Y-%m-%d").replace(
                hour=23, minute=59, second=59
            )
        except ValueError as exc:
            raise CommandError("Use YYYY-MM-DD for both dates") from exc
        if start > end:
            raise CommandError("--from-date must be before or equal to --to-date")

        try:
            with PaymentService.get_client() as client:
                rows = client.transaction_report(start, end)
        except Exception as exc:
            raise CommandError("Failed to fetch transaction report") from exc

        dry_run = options["dry_run"]
        self.stdout.write(f"Fetched {len(rows)} transactions")
        stats = Counter()
        for row in rows:
            if (
                row.transaction_type.lower() != "ecommerce"
                or row.status.upper() != "COMPLETED"
            ):
                continue
            try:
                stats[self._sync(row, dry_run)] += 1
            except Exception:
                logger.exception("Failed to sync %s", row.reference_number)
                stats["errors"] += 1

        self.stdout.write(
            f"{'Would create' if dry_run else 'Created'}: {stats['created']}"
        )
        self.stdout.write(
            f"{'Would update' if dry_run else 'Updated'}: {stats['updated']}"
        )
        self.stdout.write(f"Skipped: {stats['skipped']}")
        if stats["errors"]:
            raise CommandError(f"Could not reconcile {stats['errors']} payments")

    @staticmethod
    @transaction.atomic
    def _sync(row: TransactionRecord, dry_run: bool) -> str:
        validate_balance(
            row.total,
            row.total_refunded_amount if row.total_refunded_amount is not None else 0,
        )
        try:
            payment = Payment.objects.select_for_update().get(
                reference_query(row.reference_number)
            )
        except Payment.DoesNotExist:
            payment = None
        fields = {
            "status": Payment.Status.COMPLETED,
            "transaction_date": transaction_time(row.date),
            "fee": row.fee,
            "net_amount": row.net_amount,
            "total_refunded_amount": row.total_refunded_amount,
            "daily_transaction_id": row.daily_transaction_id,
            "customer_name": row.name,
            "customer_phone": row.phone_number,
            "customer_email": row.email,
        }
        fields = {name: value for name, value in fields.items() if value is not None}
        if payment:
            if payment.total != row.total:
                raise ValueError("Reported total differs from recorded payment")
            fields["total_refunded_amount"] = max(
                payment.total_refunded_amount, row.total_refunded_amount or 0
            )
            if all(getattr(payment, key) == value for key, value in fields.items()):
                return "skipped"

        if not dry_run:
            if row.phone_number:
                fields["client"] = ClientService.get_or_update(
                    row.phone_number, row.name, row.email
                )
            if payment:
                for name, value in fields.items():
                    setattr(payment, name, value)
                payment.save()
            else:
                Payment.objects.create(
                    ecommerce_id=uuid.uuid4(),
                    report_only=True,
                    reference_number=row.reference_number,
                    total=row.total,
                    subtotal=row.subtotal or 0,
                    tax=row.tax or 0,
                    metadata_1=row.metadata1,
                    metadata_2=row.metadata2,
                    **fields,
                )
        return "updated" if payment else "created"
