import json
import logging
from uuid import uuid4

from athm.exceptions import ATHMovilError
from django import forms
from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.contrib.admin.utils import flatten_fieldsets
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction
from django.db.models import Count, QuerySet
from django.http import HttpRequest, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from django_athm.models import Client, Payment, Refund, WebhookEvent
from django_athm.services.payment_service import PaymentService
from django_athm.services.webhook_processor import WebhookProcessor
from django_athm.utils import get_webhook_url, validate_webhook_url

logger = logging.getLogger(__name__)


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_operate_permission(self, request):
        return super().has_change_permission(request)


@admin.register(Payment)
class PaymentAdmin(ReadOnlyAdmin):
    list_display = (
        "ecommerce_id",
        "reference_number",
        "display_status_colored",
        "total",
        "total_refunded_amount",
        "transaction_date",
        "customer_name",
        "created_at",
    )
    list_display_links = ("reference_number",)
    list_filter = ("status", "created_at", "transaction_date")
    search_fields = (
        "reference_number",
        "ecommerce_id",
        "business_name",
        "daily_transaction_id",
        "customer_name",
        "customer_phone",
        "customer_email",
        "metadata_1",
        "metadata_2",
    )
    date_hierarchy = "created_at"
    ordering = ["-created_at"]

    fieldsets = (
        (
            _("Transaction Information"),
            {
                "fields": (
                    "ecommerce_id",
                    "report_only",
                    "reference_number",
                    "daily_transaction_id",
                    "status",
                    "transaction_date",
                    "created_at",
                    "updated_at",
                )
            },
        ),
        (
            _("Financial Details"),
            {
                "fields": (
                    "total",
                    "subtotal",
                    "tax",
                    "fee",
                    "net_amount",
                    "total_refunded_amount",
                    "display_is_refundable",
                    "display_refundable_amount",
                ),
                "classes": ("wide",),
            },
        ),
        (
            _("Customer & Business Information"),
            {
                "fields": (
                    "client",
                    "customer_name",
                    "customer_phone",
                    "customer_email",
                    "business_name",
                )
            },
        ),
        (
            _("Metadata & Notes"),
            {
                "classes": ("collapse",),
                "fields": ("metadata_1", "metadata_2", "message"),
            },
        ),
        (
            _("Related Webhooks"),
            {
                "classes": ("collapse",),
                "fields": ("webhooks_timeline",),
            },
        ),
    )

    readonly_fields = tuple(flatten_fieldsets(fieldsets))

    actions = ["refund_selected_payments"]

    @admin.display(description=_("Status"), ordering="status")
    def display_status_colored(self, obj: Payment) -> str:
        colors = {
            Payment.Status.COMPLETED: "green",
            Payment.Status.CANCEL: "red",
            Payment.Status.EXPIRED: "red",
            Payment.Status.CONFIRM: "orange",
            Payment.Status.OPEN: "gray",
        }
        color = colors.get(obj.status, "gray")
        return format_html(
            '<span style="color: {}; font-weight: bold;">{}</span>',
            color,
            obj.get_status_display(),
        )

    @admin.display(description=_("Is Refundable"), boolean=True)
    def display_is_refundable(self, obj: Payment) -> bool:
        return obj.is_refundable

    @admin.display(description=_("Refundable Amount"))
    def display_refundable_amount(self, obj: Payment) -> str:
        return f"${obj.refundable_amount:.2f}"

    @admin.display(description=_("Webhook Events"))
    def webhooks_timeline(self, obj: Payment) -> str:
        webhooks = obj.webhook_events.order_by("created_at")
        if not webhooks:
            return _("No webhook events")

        list_items = format_html_join(
            "",
            '<li><a href="{}">{}</a> ({}) - {}</li>',
            (
                (
                    reverse("admin:django_athm_webhookevent_change", args=[event.pk]),
                    event.get_event_type_display(),
                    _("Processed") if event.processed else _("Pending"),
                    event.created_at.strftime("%Y-%m-%d %H:%M"),
                )
                for event in webhooks
            ),
        )
        return format_html("<ul>{}</ul>", list_items)

    @transaction.non_atomic_requests
    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(request, extra_context)

    @admin.action(
        permissions=["operate"],
        description=_("Refund the remaining balance on selected payments"),
    )
    def refund_selected_payments(
        self, request: HttpRequest, queryset: QuerySet[Payment]
    ) -> TemplateResponse | None:
        payments = [p for p in queryset.order_by("pk") if p.is_refundable]
        snapshot = [
            {
                "id": str(p.pk),
                "reference": p.reference_number,
                "total": str(p.total),
                "amount": str(p.total - p.total_refunded_amount),
            }
            for p in payments
        ]
        salt = f"athm.refund.{request.user.pk}"
        if "confirm" not in request.POST:
            return TemplateResponse(
                request,
                "admin/django_athm/payment/refund_confirmation.html",
                {
                    **self.admin_site.each_context(request),
                    "title": _("Confirm refund"),
                    "payments": snapshot,
                    "confirmation": signing.dumps(
                        [uuid4().hex, snapshot], salt=salt, compress=True
                    ),
                    "opts": self.model._meta,
                    "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
                },
            )

        try:
            batch, approved = signing.loads(
                request.POST["confirm"], salt=salt, max_age=300
            )
        except signing.BadSignature as exc:
            raise PermissionDenied from exc
        if approved != snapshot:
            self.message_user(
                request,
                _("The selection or balance changed. Review the refunds again."),
                messages.ERROR,
            )
            return None

        self._issue_refunds(request, payments, batch)
        return None

    def _issue_refunds(self, request, payments, batch):
        completed = 0
        for payment in payments:
            try:
                refund = PaymentService.refund(payment, idempotency_key=batch)
            except Exception as exc:
                logger.error(
                    "Could not confirm refund for payment %s (%s)",
                    payment.pk,
                    type(exc).__name__,
                    exc_info=not isinstance(exc, ATHMovilError),
                )
                continue
            completed += 1
            self._log_refund(request, refund)

        if completed:
            self.message_user(
                request,
                ngettext("Refunded %d payment.", "Refunded %d payments.", completed)
                % completed,
                messages.SUCCESS,
            )
        unconfirmed = len(payments) - completed
        if unconfirmed:
            self.message_user(
                request,
                ngettext(
                    "Check %d unconfirmed refund in ATH Business before retrying.",
                    "Check %d unconfirmed refunds in ATH Business before retrying.",
                    unconfirmed,
                )
                % unconfirmed,
                messages.ERROR,
            )

    def _log_refund(self, request, refund):
        try:
            self.log_change(
                request,
                refund.payment,
                f"Refunded ${refund.amount} (refund {refund.pk}).",
            )
        except DatabaseError:
            logger.exception(
                "Could not log completed refund %s by user %s",
                refund.pk,
                request.user.pk,
            )
            self.message_user(
                request,
                _(
                    "The refund went through. Django could not save the admin history entry."
                ),
                messages.WARNING,
            )


@admin.register(Refund)
class RefundAdmin(ReadOnlyAdmin):
    list_display = (
        "reference_number",
        "payment_link",
        "display_amount_with_currency",
        "status",
        "transaction_date",
        "customer_name",
        "created_at",
    )
    list_display_links = ("reference_number",)
    list_filter = ("status", "transaction_date", "created_at")
    search_fields = (
        "reference_number",
        "daily_transaction_id",
        "payment__reference_number",
        "customer_name",
        "customer_phone",
        "customer_email",
    )
    date_hierarchy = "created_at"
    ordering = ["-created_at"]

    fieldsets = (
        (
            _("Refund Information"),
            {
                "fields": (
                    "id",
                    "reference_number",
                    "daily_transaction_id",
                    "status",
                    "transaction_date",
                    "created_at",
                )
            },
        ),
        (
            _("Financial Details"),
            {"fields": ("amount", "payment")},
        ),
        (
            _("Customer Information"),
            {
                "fields": (
                    "client",
                    "customer_name",
                    "customer_phone",
                    "customer_email",
                )
            },
        ),
        (
            _("Notes"),
            {"fields": ("message",)},
        ),
    )

    readonly_fields = tuple(flatten_fieldsets(fieldsets))

    @admin.display(description=_("Payment"))
    def payment_link(self, obj: Refund) -> str:
        url = reverse("admin:django_athm_payment_change", args=[obj.payment_id])
        return format_html('<a href="{}">{}</a>', url, obj.payment)

    @admin.display(description=_("Amount"))
    def display_amount_with_currency(self, obj: Refund) -> str:
        return f"${obj.amount:.2f}"

    def get_queryset(self, request: HttpRequest) -> QuerySet[Refund]:
        return super().get_queryset(request).select_related("payment", "client")


class WebhookURLForm(forms.Form):
    url = forms.URLField(
        label=_("Webhook URL"),
        help_text=_("Check the webhook URL for this site. Use HTTPS."),
        assume_scheme="https",
        validators=[validate_webhook_url],
        widget=forms.URLInput(attrs={"class": "vURLField", "size": "80"}),
    )


@admin.register(WebhookEvent)
class WebhookEventAdmin(ReadOnlyAdmin):
    list_display = (
        "id",
        "event_type",
        "processed",
        "payment_link",
        "refund_link",
        "remote_ip",
        "created_at",
    )
    list_display_links = ("id",)
    list_filter = ("event_type", "processed", "created_at")
    search_fields = (
        "id",
        "payment__reference_number",
        "payment__ecommerce_id",
        "refund__reference_number",
        "remote_ip",
        "idempotency_key",
    )
    date_hierarchy = "created_at"
    ordering = ["-created_at"]
    change_list_template = "admin/django_athm/webhookevent/change_list.html"

    fieldsets = (
        (
            _("Event Information"),
            {
                "fields": (
                    "id",
                    "idempotency_key",
                    "event_type",
                    "processed",
                    "created_at",
                    "updated_at",
                )
            },
        ),
        (
            _("Request Details"),
            {"fields": ("remote_ip",)},
        ),
        (
            _("Payload"),
            {"fields": ("payload_display",)},
        ),
        (
            _("Associations"),
            {"fields": ("payment", "refund")},
        ),
    )

    readonly_fields = tuple(flatten_fieldsets(fieldsets))

    actions = ["reprocess_events"]

    @admin.display(description=_("Payment"))
    def payment_link(self, obj: WebhookEvent) -> str:
        if obj.payment:
            url = reverse(
                "admin:django_athm_payment_change", args=[obj.payment.ecommerce_id]
            )
            return format_html('<a href="{}">{}</a>', url, obj.payment)
        return "-"

    @admin.display(description=_("Refund"))
    def refund_link(self, obj: WebhookEvent) -> str:
        if obj.refund:
            url = reverse("admin:django_athm_refund_change", args=[obj.refund.pk])
            return format_html('<a href="{}">{}</a>', url, obj.refund.reference_number)
        return "-"

    @admin.display(description=_("Payload (JSON)"))
    def payload_display(self, obj: WebhookEvent) -> str:
        return format_html(
            "<pre>{}</pre>", json.dumps(obj.payload, indent=2, ensure_ascii=False)
        )

    @admin.action(
        permissions=["operate"], description=_("Reprocess selected webhook events")
    )
    def reprocess_events(
        self, request: HttpRequest, queryset: QuerySet[WebhookEvent]
    ) -> TemplateResponse | None:
        unprocessed = queryset.filter(processed=False)

        if not unprocessed:
            self.message_user(
                request, _("No unprocessed events selected."), messages.INFO
            )
            return None

        if not request.POST.get("confirm"):
            return TemplateResponse(
                request,
                "admin/django_athm/webhookevent/reprocess_confirmation.html",
                {
                    **self.admin_site.each_context(request),
                    "title": _("Confirm reprocessing"),
                    "webhooks": unprocessed,
                    "opts": self.model._meta,
                    "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
                },
            )

        errors = 0
        for event in unprocessed:
            try:
                WebhookProcessor.process(event)
            except Exception:
                logger.exception("Could not reprocess webhook %s", event.pk)
                errors += 1

        processed = len(unprocessed) - errors
        level = messages.SUCCESS
        if errors:
            level = messages.WARNING if processed else messages.ERROR
        self.message_user(
            request,
            _("Reprocessed %(processed)d events with %(errors)d errors.")
            % {"processed": processed, "errors": errors},
            level,
        )

    def get_queryset(self, request: HttpRequest) -> QuerySet[WebhookEvent]:
        return super().get_queryset(request).select_related("payment", "refund")

    def get_urls(self):
        return [
            path(
                "install-webhooks/",
                self.admin_site.admin_view(self.install_webhooks_view),
                name="django_athm_webhookevent_install_webhooks",
            ),
            *super().get_urls(),
        ]

    def install_webhooks_view(
        self, request: HttpRequest
    ) -> TemplateResponse | HttpResponseRedirect:
        if not self.has_operate_permission(request):
            raise PermissionDenied

        form = WebhookURLForm(
            request.POST if request.method == "POST" else None,
            initial={"url": get_webhook_url(request)},
        )
        if form.is_valid():
            try:
                with PaymentService.get_client() as client:
                    client.subscribe_webhook(listener_url=form.cleaned_data["url"])
            except ATHMovilError:
                self.message_user(
                    request, _("Webhook installation failed"), messages.ERROR
                )
            else:
                self.message_user(request, _("Webhook installed"), messages.SUCCESS)
                return HttpResponseRedirect(
                    reverse("admin:django_athm_webhookevent_changelist")
                )

        return TemplateResponse(
            request,
            "admin/django_athm/webhookevent/install_webhooks.html",
            {
                **self.admin_site.each_context(request),
                "title": _("Install Webhooks"),
                "opts": self.model._meta,
                "form": form,
            },
        )


@admin.register(Client)
class ClientAdmin(ReadOnlyAdmin):
    list_display = (
        "phone_number",
        "name",
        "email",
        "payment_count",
        "refund_count",
        "created_at",
    )
    list_display_links = ("phone_number",)
    list_filter = ("created_at", "updated_at")
    search_fields = ("phone_number", "name", "email")
    date_hierarchy = "created_at"
    ordering = ["-created_at"]

    fieldsets = (
        (
            _("Client Information"),
            {
                "fields": (
                    "id",
                    "phone_number",
                    "name",
                    "email",
                    "created_at",
                    "updated_at",
                )
            },
        ),
        (
            _("Activity Summary"),
            {"fields": ("payment_count", "refund_count")},
        ),
    )

    readonly_fields = tuple(flatten_fieldsets(fieldsets))

    @admin.display(description=_("Payments"), ordering="_payments")
    def payment_count(self, obj: Client) -> int:
        return obj._payments

    @admin.display(description=_("Refunds"), ordering="_refunds")
    def refund_count(self, obj: Client) -> int:
        return obj._refunds

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                _payments=Count("payments", distinct=True),
                _refunds=Count("refunds", distinct=True),
            )
        )
