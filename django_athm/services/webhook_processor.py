import hashlib
import json
from uuid import UUID

from athm import parse_webhook
from athm.models import WebhookPayload
from django.db import transaction

from django_athm.models import Payment, Refund, WebhookEvent
from django_athm.services.client_service import ClientService
from django_athm.services.payment_service import PaymentService
from django_athm.signals import payment_cancelled, payment_completed, payment_expired
from django_athm.utils import merchant_references, reference_query


class WebhookProcessor:
    @staticmethod
    def store_event(payload: dict, remote_ip: str) -> tuple[WebhookEvent, bool]:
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
        elif kind == "refund":
            key = json.dumps(
                [
                    kind,
                    data.reference_number,
                    data.reference_transaction_id,
                    data.daily_transaction_id,
                    str(data.date),
                    str(data.total),
                ]
            )
        elif data.reference_number:
            key = f"{kind}:{data.reference_number}"
        else:
            key = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return WebhookEvent.objects.get_or_create(
            idempotency_key=hashlib.sha256(key.encode()).hexdigest()[:32],
            defaults={"event_type": kind, "payload": payload, "remote_ip": remote_ip},
        )

    @classmethod
    def process(cls, event: WebhookEvent, payload: dict | None = None) -> None:
        if event.processed:
            return
        payload = payload or event.payload
        data = parse_webhook(payload)
        is_payment = event.event_type.startswith("ecommerce_") and bool(
            data.ecommerce_id
        )
        is_refund = event.event_type == WebhookEvent.Type.REFUND_SENT

        if is_payment:
            verified, row = cls._verify_checkout(data)
        elif is_refund:
            payment, refund = cls._original(data)
            row = PaymentService.ledger(payment.reference_number, payment.total)
            if row.total_refunded_amount < data.total:
                raise ValueError("Unverified refund")

        with transaction.atomic():
            event.refresh_from_db(
                from_queryset=WebhookEvent.objects.select_for_update()
            )
            if event.processed:
                return
            event.payload = payload
            if is_refund:
                payment.refresh_from_db(
                    from_queryset=Payment.objects.select_for_update()
                )
                payment.total_refunded_amount = max(
                    payment.total_refunded_amount, row.total_refunded_amount
                )
                payment.save(update_fields=["total_refunded_amount", "updated_at"])
                event.payment, event.refund = payment, refund
            elif is_payment:
                if data.status == "completed":
                    event.payment = cls._complete(verified, row)
                elif verified.ecommerce_status == Payment.Status.CANCEL:
                    event.payment = cls._cancel(verified, data.status == "expired")
                else:
                    event.payment = Payment.objects.filter(
                        pk=UUID(data.ecommerce_id), status=Payment.Status.COMPLETED
                    ).first()
            event.processed = True
            event.save()

    @staticmethod
    def _verify_checkout(data: WebhookPayload):
        checkout = PaymentService.find(UUID(data.ecommerce_id))
        if checkout.total != data.total:
            raise ValueError("Webhook amount differs from checkout")
        if data.status != "completed":
            if checkout.ecommerce_status not in Payment.TERMINAL_STATUSES:
                raise ValueError("Unverified cancellation")
            return checkout, None

        reference = checkout.reference_number
        if checkout.ecommerce_status != Payment.Status.COMPLETED or not reference:
            raise ValueError("Unverified payment")
        if data.reference_number not in merchant_references(reference):
            raise ValueError("Webhook reference differs from checkout")
        return checkout, PaymentService.ledger(reference, checkout.total)

    @staticmethod
    def _complete(verified, row):
        payment = PaymentService.apply_status(verified, allow_create=True)
        payment.total_refunded_amount = max(
            payment.total_refunded_amount, row.total_refunded_amount
        )
        payment.customer_name = row.name or ""
        payment.customer_phone = row.phone_number or ""
        payment.customer_email = row.email or ""
        payment.client = ClientService.get_or_update(
            row.phone_number, row.name, row.email
        )
        payment.message = row.message
        payment.save()
        transaction.on_commit(
            lambda: payment_completed.send_robust(sender=Payment, payment=payment)
        )
        return payment

    @staticmethod
    def _cancel(verified, expired):
        payment = PaymentService.apply_status(verified, allow_create=True)
        prior = payment.webhook_events.filter(
            event_type__in=[
                WebhookEvent.Type.ECOMMERCE_CANCELLED,
                WebhookEvent.Type.ECOMMERCE_EXPIRED,
            ],
            processed=True,
        )
        if payment.is_successful or prior.exists():
            return payment
        if expired:
            payment.status = Payment.Status.EXPIRED
            payment.save(update_fields=["status", "updated_at"])
        signal = payment_expired if expired else payment_cancelled
        transaction.on_commit(
            lambda: signal.send_robust(sender=Payment, payment=payment)
        )
        return payment

    @staticmethod
    def _original(data: WebhookPayload):
        matches = Refund.objects.filter(reference_query(data.reference_number))
        references = set(matches.values_list("payment__reference_number", flat=True))
        original = data.reference_transaction_id
        if len(references) > 1 or (
            original
            and any(original not in merchant_references(ref) for ref in references)
        ):
            raise ValueError("Conflicting original payment references")
        payment = Payment.objects.get(
            reference_query(next(iter(references), original or data.reference_number)),
            status=Payment.Status.COMPLETED,
            report_only=False,
        )
        if data.daily_transaction_id:
            matches = matches.filter(daily_transaction_id=data.daily_transaction_id)
        candidates = list(matches[:2])
        if len(candidates) == 1:
            refund = candidates[0]
            if refund.amount != data.total:
                raise ValueError("Conflicting refund amount")
            return payment, refund
        return payment, None
