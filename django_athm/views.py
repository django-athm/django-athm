import json
import logging
from functools import wraps
from uuid import UUID

from athm import exceptions as athm
from django import forms
from django.contrib.auth.decorators import login_not_required
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_GET, require_POST

from django_athm.models import Payment
from django_athm.services import PaymentService, WebhookProcessor
from django_athm.utils import validate_phone_number

logger = logging.getLogger(__name__)


class CheckoutForm(forms.Form):
    total = forms.DecimalField(min_value=1, max_value=1500, decimal_places=2)
    subtotal = forms.DecimalField(
        min_value=0, max_value=1500, decimal_places=2, required=False
    )
    tax = forms.DecimalField(
        min_value=0, max_value=1500, decimal_places=2, required=False
    )
    phone_number = forms.CharField()

    def clean_phone_number(self):
        return validate_phone_number(self.cleaned_data["phone_number"])


def _json(request):
    try:
        data = json.loads(request.body)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def process_webhook_request(request):
    payload = _json(request)
    if payload is None:
        return HttpResponse(status=200)
    try:
        event, _ = WebhookProcessor.store_event(
            payload, remote_ip=request.META.get("REMOTE_ADDR") or "0.0.0.0"
        )
    except (athm.ValidationError, ValueError):
        logger.warning("Invalid ATH Móvil webhook")
        return HttpResponse(status=200)
    if not event.processed:
        try:
            WebhookProcessor.process(event)
        except Exception:
            logger.exception("Webhook processing failed for event %s", event.pk)
            return HttpResponse(status=503)
    return HttpResponse(status=200)


@transaction.non_atomic_requests
@login_not_required
@csrf_exempt
@require_POST
def webhook(request):
    return process_webhook_request(request)


def _checkout_post(view):
    @require_POST
    @csrf_protect
    @wraps(view)
    def handle(request):
        data = _json(request)
        if data is None:
            return JsonResponse({"error": "Invalid JSON"}, status=400)
        try:
            return view(request, data)
        except (athm.NetworkError, athm.TimeoutError, athm.InternalServerError):
            return JsonResponse(
                {"error": "ATH Móvil is temporarily unavailable"}, status=503
            )
        except athm.ATHMovilError:
            logger.warning("ATH Móvil request failed in %s", view.__name__)
            return JsonResponse({"error": "ATH Móvil request failed"}, status=502)

    return handle


@_checkout_post
def initiate(request, data):
    form = CheckoutForm(data)
    if not form.is_valid():
        return JsonResponse({"error": f"Invalid {next(iter(form.errors))}"}, status=400)
    try:
        payment, token = PaymentService.initiate(
            **form.cleaned_data,
            metadata_1=str(data.get("metadata_1", ""))[:40],
            metadata_2=str(data.get("metadata_2", ""))[:40],
            items=data.get("items"),
        )
    except (athm.ValidationError, ValueError):
        return JsonResponse({"error": "Invalid payment details"}, status=400)
    request.session[f"athm_auth_{payment.pk}"] = token
    return JsonResponse({"ecommerce_id": payment.pk, "status": payment.status})


def _payment_response(payment):
    return JsonResponse(
        {"status": payment.status, "reference_number": payment.reference_number}
    )


@require_GET
@never_cache
def status(request):
    try:
        payment = Payment.objects.get(pk=UUID(request.GET.get("ecommerce_id", "")))
    except ValueError:
        return JsonResponse({"error": "Invalid ecommerce_id"}, status=400)
    except Payment.DoesNotExist:
        return JsonResponse({"error": "Payment not found"}, status=404)
    PaymentService.sync_status(payment)
    return _payment_response(payment)


def _session_payment(view):
    @_checkout_post
    @wraps(view)
    def handle(request, data):
        try:
            pk = UUID(str(data.get("ecommerce_id", "")))
        except ValueError:
            return JsonResponse({"error": "Invalid ecommerce_id"}, status=400)
        key = f"athm_auth_{pk}"
        token = request.session.get(key)
        if not token:
            return JsonResponse({"error": "Session expired"}, status=400)
        try:
            payment = Payment.objects.get(pk=pk)
        except Payment.DoesNotExist:
            return JsonResponse({"error": "Payment not found"}, status=404)
        response = view(payment, token)
        if response.status_code == 200:
            del request.session[key]
        return response

    return handle


@_session_payment
def authorize(payment, token):
    if payment.status == Payment.Status.CONFIRM:
        reference = PaymentService.authorize(
            payment.pk, token, expected_total=payment.total
        )
        Payment.objects.filter(pk=payment.pk, status=Payment.Status.CONFIRM).update(
            status=Payment.Status.COMPLETED,
            reference_number=reference,
            updated_at=timezone.now(),
        )
        payment.refresh_from_db()
    if payment.status != Payment.Status.COMPLETED:
        return JsonResponse({"error": "Payment is not confirmed"}, status=409)
    return _payment_response(payment)


@_session_payment
def cancel(payment, token):
    if payment.status not in Payment.TERMINAL_STATUSES:
        PaymentService.cancel(payment.pk)
        payment.refresh_from_db(fields=["status"])
    if payment.is_successful:
        return JsonResponse({"error": "Payment already completed"}, status=409)
    return JsonResponse({"status": "cancelled"})
