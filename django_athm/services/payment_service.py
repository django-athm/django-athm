import logging
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from athm.client import ATHMovilClient
from athm.exceptions import ATHMovilError
from athm.models import (
    PaymentItem,
    RefundResponse,
    RefundTransaction,
    TransactionData,
    TransactionRecord,
)
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from django_athm.conf import settings as app_settings
from django_athm.models import Operation, Payment, Refund
from django_athm.signals import refund_sent
from django_athm.utils import merchant_references, reference_query, transaction_time

logger = logging.getLogger(__name__)


class PaymentConflict(ValueError):
    pass


def _claim():
    if not connection.in_atomic_block and not transaction.get_autocommit():
        raise RuntimeError("Payment operations require autocommit")
    return transaction.atomic(durable=True)


def _reserve(kind, key, amount, payment=None):
    if payment and payment.operations.filter(finished_at=None).exists():
        raise PaymentConflict("Payment has an unresolved operation")
    if not key or len(key) > 180:
        raise ValueError("Invalid operation key")
    try:
        return Operation.objects.create(
            key=f"{kind}:{key}",
            kind=kind,
            amount=amount,
            payment=payment,
            refunded_before=payment.total_refunded_amount if payment else 0,
        )
    except IntegrityError as exc:
        raise PaymentConflict("Operation already submitted") from exc


def _valid_amount(amount: Decimal | None, *, minimum=Decimal("0.01"), maximum=1500):
    if amount is None or not amount.is_finite():
        return False
    return minimum <= amount <= maximum and amount == round(amount, 2)


def _transaction(response, pk):
    data = response.data
    if (
        response.status != "success"
        or not data
        or data.ecommerce_id.lower() != str(pk)
        or not _valid_amount(data.total)
    ):
        raise ATHMovilError("Invalid payment response")
    return data


def validate_balance(total, refunded):
    if not _valid_amount(total):
        raise ATHMovilError("Invalid payment total")
    if not _valid_amount(refunded, minimum=0, maximum=total):
        raise ATHMovilError("Invalid refund total")


class PaymentService:
    @staticmethod
    def get_client() -> ATHMovilClient:
        return ATHMovilClient(
            public_token=app_settings.PUBLIC_TOKEN,
            private_token=app_settings.PRIVATE_TOKEN,
            max_retries=0,
        )

    @classmethod
    def fetch_transaction_report(
        cls,
        from_date: str,
        to_date: str,
    ) -> list[dict]:
        with cls.get_client() as client:
            records = client.transaction_report(
                datetime.fromisoformat(from_date), datetime.fromisoformat(to_date)
            )
        result = []
        for record in records:
            row = record.model_dump(mode="json", by_alias=True, exclude_none=True)
            if "total_refunded_amount" in row:
                row["totalRefundAmount"] = row.pop("total_refunded_amount")
            if "dailyTransactionId" in row:
                row["dailyTransactionID"] = row.pop("dailyTransactionId")
            result.append(row)
        return result

    @classmethod
    def initiate(
        cls,
        total: Decimal,
        phone_number: str,
        *,
        order_id: str,
        subtotal: Decimal | None = None,
        tax: Decimal | None = None,
        metadata_1: str = "",
        metadata_2: str = "",
        items: list[dict] | None = None,
    ) -> tuple[Payment, str]:
        if items is not None and (
            not isinstance(items, list)
            or not all(isinstance(item, dict) for item in items)
        ):
            raise ValueError("Invalid items")
        athm_items = [
            PaymentItem(
                name=item.get("name"),
                description=item.get("description", ""),
                quantity=item.get("quantity", 1),
                price=item.get("price"),
                tax=str(item.get("tax", 0)),
                metadata=item.get("metadata", ""),
            )
            for item in items or []
        ]

        with _claim():
            operation = _reserve(Operation.Kind.INITIATE, order_id, total)
        with cls.get_client() as client:
            response = client.create_payment(
                total=str(total),
                phone_number=phone_number,
                subtotal=str(subtotal) if subtotal is not None else None,
                tax=str(tax) if tax is not None else None,
                metadata1=metadata_1,
                metadata2=metadata_2,
                items=athm_items,
            )

        if response.status != "success" or not response.data.auth_token:
            raise ATHMovilError("Payment request was not confirmed")
        ecommerce_id = UUID(response.data.ecommerce_id)
        auth_token = response.data.auth_token

        with transaction.atomic():
            payment = Payment.objects.create(
                ecommerce_id=ecommerce_id,
                status=Payment.Status.OPEN,
                total=total,
                subtotal=subtotal or Decimal("0.00"),
                tax=tax or Decimal("0.00"),
                metadata_1=metadata_1,
                metadata_2=metadata_2,
            )

            operation.payment = payment
            operation.finished_at = timezone.now()
            operation.save()

        logger.info("[django-athm] Created local payment record %s", ecommerce_id)

        return payment, auth_token

    @classmethod
    def update_phone_number(
        cls,
        ecommerce_id: UUID,
        phone_number: str,
        auth_token: str,
    ) -> None:
        with cls.get_client() as client:
            result = client.update_phone_number(
                ecommerce_id=str(ecommerce_id),
                phone_number=phone_number,
                auth_token=auth_token,
            )

        if result.status != "success":
            raise ATHMovilError("Phone number update was not confirmed")

    @classmethod
    def find(cls, ecommerce_id: UUID) -> TransactionData:
        with cls.get_client() as client:
            return _transaction(
                client.find_payment(ecommerce_id=str(ecommerce_id)), ecommerce_id
            )

    @classmethod
    def find_status(cls, ecommerce_id: UUID) -> str:
        return cls.find(ecommerce_id).ecommerce_status

    @staticmethod
    @transaction.atomic
    def apply_status(data: TransactionData, *, allow_create=False) -> Payment:
        """Apply a verified checkout update. Only completion can supersede a final status."""
        payment = _locked_checkout(data, allow_create=allow_create)
        status = data.ecommerce_status

        if status == Payment.Status.COMPLETED:
            _apply_completion(payment, data)
        elif payment.status in Payment.TERMINAL_STATUSES:
            return payment
        elif status in (Payment.Status.OPEN, payment.status):
            return payment

        payment.status = status
        payment.save()
        if status in Payment.TERMINAL_STATUSES:
            payment.operations.filter(
                kind__in=[Operation.Kind.AUTHORIZE, Operation.Kind.CANCEL],
                finished_at=None,
            ).update(finished_at=timezone.now())
        return payment

    @classmethod
    def sync_status(cls, payment: Payment) -> str:
        if payment.status not in Payment.TERMINAL_STATUSES:
            try:
                cls.apply_status(cls.find(payment.pk))
            except (ATHMovilError, ValueError):
                logger.warning("Could not poll payment %s", payment.pk)
            payment.refresh_from_db()
        return payment.status

    @classmethod
    def authorize(
        cls,
        ecommerce_id: UUID,
        auth_token: str,
        *,
        expected_total: Decimal | None = None,
    ) -> str:
        if Operation.objects.filter(payment_id=ecommerce_id, finished_at=None).exists():
            raise PaymentConflict("Payment has an unresolved operation")
        confirmed = cls.find(ecommerce_id)
        if confirmed.ecommerce_status != Payment.Status.CONFIRM:
            cls.apply_status(confirmed)
            raise PaymentConflict("Checkout is no longer awaiting authorization")
        with _claim():
            payment = Payment.objects.select_for_update().get(pk=ecommerce_id)
            if (
                payment.status != Payment.Status.CONFIRM
                or payment.total != confirmed.total
                or (expected_total is not None and expected_total != payment.total)
            ):
                raise PaymentConflict("Payment is not confirmed")
            _reserve(Operation.Kind.AUTHORIZE, str(payment.pk), payment.total, payment)
        with cls.get_client() as client:
            result = client.authorize_payment(
                ecommerce_id=str(ecommerce_id), auth_token=auth_token
            )
        data = _transaction(result, ecommerce_id)
        if data.ecommerce_status != Payment.Status.COMPLETED:
            raise ATHMovilError("Authorization did not confirm payment")
        return cls.apply_status(data).reference_number

    @classmethod
    def cancel(cls, ecommerce_id: UUID) -> None:
        with _claim():
            payment = Payment.objects.select_for_update().get(pk=ecommerce_id)
            if payment.status in Payment.TERMINAL_STATUSES:
                raise PaymentConflict("Payment is already closed")
            op = _reserve(
                Operation.Kind.CANCEL, str(payment.pk), payment.total, payment
            )
        with cls.get_client() as client:
            response = client.cancel_payment(ecommerce_id=str(ecommerce_id))
        if response.status != "success" or response.data != "Payment Cancelled.":
            raise ATHMovilError("Cancellation was not confirmed")
        with transaction.atomic():
            payment = Payment.objects.select_for_update().get(pk=ecommerce_id)
            if payment.is_successful:
                raise PaymentConflict("Payment already completed")
            if payment.status in Payment.TERMINAL_STATUSES:
                return
            payment.status = Payment.Status.CANCEL
            payment.save(update_fields=["status", "updated_at"])
            op.finished_at = timezone.now()
            op.save(update_fields=["finished_at"])

    @classmethod
    def ledger(cls, reference: str, total: Decimal) -> TransactionRecord:
        with cls.get_client() as client:
            rows = client.search_transactions(reference_number=reference)
        matches = [
            r
            for r in rows
            if r.transaction_type.lower() == "ecommerce"
            and r.reference_number in merchant_references(reference)
        ]
        if (
            len(matches) != 1
            or matches[0].status.upper() != "COMPLETED"
            or matches[0].total != total
        ):
            raise ATHMovilError("Could not verify original payment")
        row = matches[0]
        validate_balance(row.total, row.total_refunded_amount)
        return row

    @classmethod
    def verified_balance(cls, payment: Payment) -> Decimal:
        data = cls.find(payment.pk)
        if (
            data.ecommerce_status != Payment.Status.COMPLETED
            or data.reference_number != payment.reference_number
            or data.total != payment.total
        ):
            raise PaymentConflict("Checkout does not match original transaction")
        row = cls.ledger(payment.reference_number, payment.total)
        if (
            data.total_refunded_amount is not None
            and data.total_refunded_amount != row.total_refunded_amount
        ):
            raise PaymentConflict("Provider balances disagree")
        return row.total_refunded_amount

    @classmethod
    def reconcile_refund(cls, operation: Operation, *, outcome: str) -> None:
        """Record the merchant's confirmed outcome without sending a refund."""
        if outcome not in ("completed", "declined"):
            raise ValueError("Confirm the refund outcome with ATH Business first")
        payment = operation.payment
        balance = cls.verified_balance(payment)
        with transaction.atomic():
            payment.refresh_from_db(from_queryset=Payment.objects.select_for_update())
            op = payment.operations.select_for_update().get(
                pk=operation.pk, kind=Operation.Kind.REFUND, finished_at=None
            )
            expected = op.refunded_before + (op.amount if outcome == "completed" else 0)
            if balance != expected or payment.total_refunded_amount > balance:
                raise PaymentConflict(
                    "Merchant balance does not confirm refund outcome"
                )
            payment.total_refunded_amount = balance
            payment.save(update_fields=["total_refunded_amount", "updated_at"])
            op.finished_at = timezone.now()
            op.resolution = outcome
            op.save(update_fields=["finished_at", "resolution"])

    @classmethod
    def refund(
        cls,
        payment: Payment,
        amount: Decimal | None = None,
        message: str = "",
        *,
        idempotency_key: str | None = None,
    ) -> Refund:
        """Reserve the refund before submission. Leave it pending on any uncertainty."""
        operation = cls._reserve_refund(payment, amount, idempotency_key)
        message = message[:50]
        with cls.get_client() as client:
            response = client.refund_payment(
                reference_number=operation.payment.reference_number,
                amount=str(operation.amount),
                message=message,
            )
        confirmed = _confirmed_refund(response, operation)
        return _record_refund(operation, confirmed, message)

    @classmethod
    def _reserve_refund(cls, payment, amount, idempotency_key) -> Operation:
        if amount is not None:
            if not _valid_amount(amount):
                raise ValueError(
                    "Refunds must be between $0.01 and $1,500 in whole cents"
                )
            if not idempotency_key:
                raise ValueError(
                    "An explicit refund amount requires an idempotency key"
                )
        if not payment.is_refundable:
            raise PaymentConflict("Payment is not refundable")
        balance = cls.verified_balance(payment)
        if payment.total_refunded_amount != balance:
            raise PaymentConflict("Check the refunded amount in ATH Business")

        with _claim():
            current = _lock_same_checkout(payment)
            if not current.is_refundable or current.total_refunded_amount != balance:
                raise PaymentConflict("The refundable balance changed")

            available = current.total - balance
            if amount is None:
                amount = available
            if amount > available:
                raise ValueError("Refund exceeds available balance")
            return _reserve(
                Operation.Kind.REFUND,
                f"{current.pk}:{idempotency_key or 'full'}",
                amount,
                current,
            )


def _locked_checkout(data: TransactionData, *, allow_create: bool) -> Payment:
    pk = UUID(data.ecommerce_id)
    payments = Payment.objects.select_for_update()
    if allow_create:
        payment, _ = payments.get_or_create(
            pk=pk,
            defaults={
                "total": data.total,
                "subtotal": data.subtotal or 0,
                "tax": data.tax or 0,
                "metadata_1": data.metadata1,
                "metadata_2": data.metadata2,
            },
        )
    else:
        payment = payments.get(pk=pk)
    if payment.total != data.total:
        raise ATHMovilError("Payment total changed")
    return payment


def _apply_completion(payment: Payment, data: TransactionData) -> None:
    reference = data.reference_number
    if not reference or not reference.strip():
        raise ATHMovilError("Missing payment reference")
    if payment.reference_number not in (None, reference):
        raise ATHMovilError("Conflicting payment reference")

    _merge_report(payment, reference)
    payment.reference_number = reference
    if data.total_refunded_amount is not None:
        validate_balance(payment.total, data.total_refunded_amount)
        payment.total_refunded_amount = max(
            payment.total_refunded_amount, data.total_refunded_amount
        )
    if data.transaction_date:
        payment.transaction_date = transaction_time(data.transaction_date)
    if data.daily_transaction_id:
        payment.daily_transaction_id = data.daily_transaction_id
    if data.business_name:
        payment.business_name = data.business_name
    if data.fee is not None:
        payment.fee = data.fee
    if data.net_amount is not None:
        payment.net_amount = data.net_amount


def _merge_report(payment: Payment, reference: str) -> None:
    """Reports can arrive before checkout and lack the checkout ID."""
    others = Payment.objects.select_for_update().exclude(pk=payment.pk)
    try:
        report = others.get(reference_query(reference))
    except Payment.DoesNotExist:
        return

    if not report.report_only or report.total != payment.total:
        raise ATHMovilError("Reference belongs to another checkout")

    payment.total_refunded_amount = max(
        payment.total_refunded_amount, report.total_refunded_amount
    )
    payment.client_id = report.client_id
    payment.customer_phone = report.customer_phone
    payment.customer_email = report.customer_email
    payment.customer_name = report.customer_name
    payment.fee = report.fee
    payment.net_amount = report.net_amount
    payment.transaction_date = report.transaction_date
    deleted, _ = report.delete()
    if deleted != 1:
        raise PaymentConflict("Report entry has dependent records")


def _lock_same_checkout(payment: Payment) -> Payment:
    current = Payment.objects.select_for_update().get(pk=payment.pk)
    if (
        current.reference_number != payment.reference_number
        or current.total != payment.total
    ):
        raise PaymentConflict("The payment reference or total changed")
    return current


def _confirmed_refund(
    response: RefundResponse, operation: Operation
) -> RefundTransaction:
    if response.status != "success":
        raise ATHMovilError("ATH Móvil did not confirm the refund")

    refund = response.data.refund
    if refund.transaction_type not in (None, "REFUND") or refund.status != "COMPLETED":
        raise ATHMovilError("Expected a completed refund")
    if not refund.reference_number or not refund.reference_number.strip():
        raise ATHMovilError("Missing refund reference")
    if refund.refunded_amount != operation.amount:
        raise ATHMovilError("Refund amount differs from the requested amount")

    original = response.data.original_transaction
    payment = operation.payment
    if (
        original.transaction_type not in (None, "PAYMENT", "ECOMMERCE")
        or original.status != "COMPLETED"
    ):
        raise ATHMovilError("Expected a completed payment")
    if original.reference_number not in merchant_references(payment.reference_number):
        raise ATHMovilError("Refund belongs to another payment")
    if original.total != payment.total:
        raise ATHMovilError("Original payment total changed")
    if original.total_refunded_amount != operation.refunded_before + operation.amount:
        raise ATHMovilError("Unexpected refund balance")
    return refund


@transaction.atomic
def _record_refund(
    operation: Operation, data: RefundTransaction, message: str
) -> Refund:
    payment = _lock_same_checkout(operation.payment)
    cumulative = operation.refunded_before + operation.amount
    # A verified webhook may have already applied this refund.
    if payment.total_refunded_amount not in (operation.refunded_before, cumulative):
        raise PaymentConflict("Refund balance changed during submission")
    operation.refresh_from_db(
        fields=["finished_at"], from_queryset=Operation.objects.select_for_update()
    )
    if operation.finished_at:
        raise PaymentConflict("Refund already reconciled")

    refund = Refund.objects.create(
        payment=payment,
        reference_number=data.reference_number,
        daily_transaction_id=data.daily_transaction_id or "",
        amount=operation.amount,
        message=message,
        customer_name=data.name or "",
        customer_phone=data.phone_number or "",
        customer_email=data.email or "",
        client_id=payment.client_id,
        transaction_date=transaction_time(data.date) if data.date else timezone.now(),
    )
    payment.total_refunded_amount = cumulative
    payment.save(update_fields=["total_refunded_amount", "updated_at"])
    operation.finished_at = timezone.now()
    operation.save(update_fields=["finished_at"])
    transaction.on_commit(
        lambda: refund_sent.send_robust(sender=Refund, refund=refund, payment=payment)
    )
    return refund
