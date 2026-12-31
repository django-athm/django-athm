import logging
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from athm.client import ATHMovilClient
from athm.exceptions import ATHMovilError
from athm.models import PaymentItem as ATHMovilPaymentItem
from django.db import transaction
from django.utils import timezone

from django_athm.conf import settings as app_settings
from django_athm.models import Payment, Refund
from django_athm.utils import transaction_time

logger = logging.getLogger(__name__)


class PaymentService:
    @staticmethod
    def get_client() -> ATHMovilClient:
        return ATHMovilClient(
            public_token=app_settings.PUBLIC_TOKEN,
            private_token=app_settings.PRIVATE_TOKEN,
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
            ATHMovilPaymentItem(
                name=item.get("name"),
                description=item.get("description", ""),
                quantity=item.get("quantity", 1),
                price=item.get("price"),
                tax=str(item.get("tax", 0)),
                metadata=item.get("metadata", ""),
            )
            for item in items or []
        ]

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

        ecommerce_id = UUID(response.data.ecommerce_id)
        auth_token = response.data.auth_token

        payment = Payment.objects.create(
            ecommerce_id=ecommerce_id,
            status=Payment.Status.OPEN,
            total=total,
            subtotal=subtotal or Decimal("0.00"),
            tax=tax or Decimal("0.00"),
            metadata_1=metadata_1,
            metadata_2=metadata_2,
        )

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
            client.update_phone_number(
                ecommerce_id=str(ecommerce_id),
                phone_number=phone_number,
                auth_token=auth_token,
            )

        logger.info("[django-athm] Updated phone number for payment %s", ecommerce_id)

    @classmethod
    def find_status(cls, ecommerce_id: UUID) -> str:
        with cls.get_client() as client:
            transaction_response = client.find_payment(ecommerce_id=str(ecommerce_id))
        data = transaction_response.data
        if data and data.ecommerce_id.lower() != str(ecommerce_id):
            raise ATHMovilError("Status response belongs to another payment")
        status = data.ecommerce_status if data else Payment.Status.OPEN
        logger.debug("[django-athm] find_status %s -> %s", ecommerce_id, status)
        return status

    @classmethod
    def authorize(
        cls,
        ecommerce_id: UUID,
        auth_token: str,
        *,
        expected_total: Decimal | None = None,
    ) -> str:
        with cls.get_client() as client:
            result = client.authorize_payment(
                ecommerce_id=str(ecommerce_id), auth_token=auth_token
            )
        data = result.data
        if (
            not data
            or data.ecommerce_status != Payment.Status.COMPLETED
            or data.ecommerce_id.lower() != str(ecommerce_id)
            or not data.reference_number
            or (
                expected_total is not None
                and data.total is not None
                and data.total != expected_total
            )
        ):
            raise ATHMovilError("Authorization did not confirm the requested payment")
        return data.reference_number

    @classmethod
    def cancel(cls, ecommerce_id: UUID) -> None:
        with cls.get_client() as client:
            client.cancel_payment(ecommerce_id=str(ecommerce_id))
        Payment.objects.filter(pk=ecommerce_id).exclude(
            status__in=Payment.TERMINAL_STATUSES
        ).update(status=Payment.Status.CANCEL, updated_at=timezone.now())

    @classmethod
    @transaction.atomic
    def refund(
        cls,
        payment: Payment,
        amount: Decimal | None = None,
        message: str = "",
    ) -> Refund:
        payment = Payment.objects.select_for_update().get(pk=payment.pk)
        if not payment.is_refundable:
            raise ValueError(
                f"[django-athm] Payment {payment.ecommerce_id} is not refundable"
            )

        if not payment.reference_number:
            raise ValueError(
                f"[django-athm] Payment {payment.ecommerce_id} has no reference number"
            )

        refund_amount = amount if amount is not None else payment.refundable_amount

        if not refund_amount.is_finite() or refund_amount <= 0:
            raise ValueError("[django-athm] Refund amount must be positive")

        if refund_amount > payment.refundable_amount:
            raise ValueError(
                f"[django-athm] Refund amount {refund_amount} exceeds "
                f"refundable amount {payment.refundable_amount}"
            )

        message = message[:50]
        with cls.get_client() as client:
            response = client.refund_payment(
                reference_number=payment.reference_number,
                amount=str(refund_amount),
                message=message,
            )

        data = response.data.refund
        original = response.data.original_transaction
        if (
            not data.reference_number
            or data.status != "COMPLETED"
            or data.refunded_amount != refund_amount
            or original.reference_number != payment.reference_number
        ):
            raise ATHMovilError("Refund response did not confirm the requested payment")
        refund = Refund.objects.create(
            payment=payment,
            reference_number=data.reference_number,
            daily_transaction_id=data.daily_transaction_id or "",
            amount=refund_amount,
            message=message,
            customer_name=data.name or "",
            customer_phone=data.phone_number or "",
            customer_email=data.email or "",
            client=payment.client,
            transaction_date=transaction_time(data.date)
            if data.date
            else timezone.now(),
        )
        payment.total_refunded_amount = max(
            payment.total_refunded_amount + refund.amount,
            original.total_refunded_amount or 0,
        )
        payment.save(update_fields=["total_refunded_amount", "updated_at"])
        return refund

    @classmethod
    def sync_status(cls, payment: Payment) -> str:
        if payment.status in Payment.TERMINAL_STATUSES:
            return payment.status
        try:
            status = cls.find_status(payment.ecommerce_id).upper()
        except ATHMovilError:
            logger.warning("Could not poll payment %s", payment.pk)
            return payment.status

        if status != payment.status and status in (
            Payment.Status.CONFIRM,
            Payment.Status.CANCEL,
            Payment.Status.EXPIRED,
        ):
            Payment.objects.filter(pk=payment.pk, status=payment.status).update(
                status=status, updated_at=timezone.now()
            )
            payment.refresh_from_db()
        return payment.status
