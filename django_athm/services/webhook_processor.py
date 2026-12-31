import hashlib
import json
from decimal import Decimal
from uuid import UUID

from athm import parse_webhook
from athm.models import WebhookPayload
from django.db import transaction
from django.db.models import Sum

from django_athm.models import Payment, Refund, WebhookEvent
from django_athm.services.client_service import ClientService
from django_athm.signals import (
    payment_cancelled,
    payment_completed,
    payment_expired,
    refund_sent,
)
from django_athm.utils import transaction_time


class WebhookProcessor:
    @staticmethod
    def store_event(payload: dict, remote_ip: str) -> tuple[WebhookEvent, bool]:
        # Validate before reserving a key so malformed data cannot block a later delivery.
        data = parse_webhook(payload)
        kind = data.transaction_type
        if kind == "ecommerce":
            kind = f"ecommerce_{data.status}"
            if data.status == "completed" and not data.reference_number:
                raise ValueError("Missing payment reference")
        elif kind == "refund" and (
            not data.reference_number or data.status != "completed" or data.total <= 0
        ):
            raise ValueError("Invalid refund")
        if kind.startswith("ecommerce_") and data.ecommerce_id:
            status = "CANCEL" if data.status == "cancelled" else data.status.upper()
            key = f"{UUID(data.ecommerce_id)}:{status}"
        elif data.reference_number:
            key = f"{kind}:{data.reference_number}"
        else:
            # Evertec's expired example has neither an ID nor a reference.
            key = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return WebhookEvent.objects.get_or_create(
            idempotency_key=hashlib.sha256(key.encode()).hexdigest()[:32],
            defaults={"event_type": kind, "payload": payload, "remote_ip": remote_ip},
        )

    @classmethod
    @transaction.atomic
    def process(
        cls, event: WebhookEvent, normalized: WebhookPayload | None = None
    ) -> None:
        event.refresh_from_db(from_queryset=WebhookEvent.objects.select_for_update())
        if event.processed:
            return
        data = normalized or parse_webhook(event.payload)
        if event.event_type == WebhookEvent.Type.REFUND_SENT:
            cls._handle_refund(event, data)
        elif event.event_type.startswith("ecommerce_") and data.ecommerce_id:
            cls._handle_payment(event, data)
        cls.mark_processed(event)

    @staticmethod
    def mark_processed(event: WebhookEvent) -> None:
        event.processed = True
        event.save(update_fields=["processed", "payment", "refund", "updated_at"])

    @staticmethod
    def _client(data: WebhookPayload):
        return ClientService.get_or_update(
            phone_number=data.phone_number, name=data.name or "", email=data.email or ""
        )

    @classmethod
    def _handle_payment(cls, event: WebhookEvent, normalized: WebhookPayload) -> None:
        payment, _ = Payment.objects.select_for_update().get_or_create(
            ecommerce_id=UUID(normalized.ecommerce_id),
            defaults={
                "status": Payment.Status.OPEN,
                "total": normalized.total,
                "subtotal": normalized.subtotal or Decimal("0"),
                "tax": normalized.tax or Decimal("0"),
                "metadata_1": normalized.metadata1 or "",
                "metadata_2": normalized.metadata2 or "",
            },
        )
        event.payment = payment
        if event.event_type == WebhookEvent.Type.ECOMMERCE_COMPLETED:
            if payment.total != normalized.total or (
                payment.reference_number
                and payment.reference_number != normalized.reference_number
            ):
                raise ValueError("Webhook conflicts with recorded payment")
            payment.reference_number = normalized.reference_number
            payment.daily_transaction_id = normalized.daily_transaction_id or ""
            payment.fee = normalized.fee or Decimal("0")
            payment.net_amount = normalized.net_amount or Decimal("0")
            payment.total_refunded_amount = max(
                payment.total_refunded_amount, normalized.total_refunded_amount or 0
            )
            payment.customer_name = normalized.name or ""
            payment.customer_phone = normalized.phone_number or ""
            payment.customer_email = normalized.email or ""
            payment.message = normalized.message or ""
            payment.business_name = normalized.business_name or ""
            payment.transaction_date = transaction_time(
                normalized.transaction_date or normalized.date
            )
            payment.client = cls._client(normalized)
            payment.status = Payment.Status.COMPLETED

            signal = payment_completed
        else:
            status, signal = (
                (Payment.Status.CANCEL, payment_cancelled)
                if event.event_type == WebhookEvent.Type.ECOMMERCE_CANCELLED
                else (Payment.Status.EXPIRED, payment_expired)
            )
            if payment.status in Payment.TERMINAL_STATUSES and payment.status != status:
                return
            payment.status = status
        payment.save()
        transaction.on_commit(
            lambda: signal.send_robust(sender=Payment, payment=payment)
        )

    @classmethod
    def _handle_refund(cls, event: WebhookEvent, normalized: WebhookPayload) -> None:
        refund = (
            Refund.objects.select_related("payment")
            .filter(reference_number=normalized.reference_number)
            .first()
        )
        if refund:
            payment = refund.payment
            if refund.amount != normalized.total:
                raise ValueError("Refund amount conflicts with existing record")
        else:
            # Some refund notices only include the original transaction reference.
            payment = Payment.objects.select_for_update().get(
                reference_number=normalized.reference_transaction_id
                or normalized.reference_number
            )
            refund = Refund.objects.create(
                payment=payment,
                reference_number=normalized.reference_number,
                daily_transaction_id=normalized.daily_transaction_id or "",
                amount=normalized.total,
                message=(normalized.message or "")[:50],
                customer_name=normalized.name or "",
                customer_phone=normalized.phone_number or "",
                customer_email=normalized.email or "",
                client=cls._client(normalized),
                transaction_date=transaction_time(
                    normalized.transaction_date or normalized.date
                ),
            )
            # A report may already include this refund or earlier unobserved refunds.
            recorded = payment.refunds.aggregate(total=Sum("amount"))["total"]
            if recorded > payment.total:
                raise ValueError("Refunds exceed payment total")
            payment.total_refunded_amount = max(payment.total_refunded_amount, recorded)
            payment.save(update_fields=["total_refunded_amount", "updated_at"])
        event.payment = payment
        event.refund = refund
        transaction.on_commit(
            lambda: refund_sent.send_robust(
                sender=Refund, refund=refund, payment=payment
            )
        )
