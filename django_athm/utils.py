import re
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from django.conf import settings as django_settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db.models import Q
from django.urls import reverse

from django_athm.conf import settings

PUERTO_RICO = timezone(timedelta(hours=-4))


def merchant_references(reference: str) -> tuple[str, ...]:
    """ATH Business can omit the numeric checkout prefix in its response."""
    match = re.fullmatch(r"[0-9]+-([0-9a-fA-F]{32})", reference)
    return (reference, match[1]) if match else (reference,)


def reference_query(reference: str) -> Q:
    query = Q(reference_number__in=merchant_references(reference))
    if re.fullmatch(r"[0-9a-fA-F]{32}", reference):
        query |= Q(reference_number__regex=rf"^[0-9]+-{reference}$")
    return query


def transaction_time(value: datetime | str) -> datetime:
    if isinstance(value, str):
        if value.isdecimal():
            value = datetime.fromtimestamp(int(value) / 1000, UTC)
        else:
            value = datetime.fromisoformat(value)
    if not django_settings.USE_TZ:
        return (
            value.astimezone(PUERTO_RICO).replace(tzinfo=None)
            if value.tzinfo
            else value
        )
    return value if value.tzinfo else value.replace(tzinfo=PUERTO_RICO)


def validate_phone_number(value: Any) -> str:
    phone = str(value or "").replace("-", "").replace(" ", "").strip()

    if len(phone) != 10 or not phone.isascii() or not phone.isdigit():
        raise ValidationError("Invalid phone number")

    return phone


def normalize_phone_number(phone: str | None) -> str:
    return "".join(c for c in str(phone or "") if c.isdigit())


def get_webhook_url(request=None):
    if settings.WEBHOOK_URL:
        return settings.WEBHOOK_URL

    if request:
        return request.build_absolute_uri(reverse("django_athm:webhook"))

    raise ValidationError(
        "Set DJANGO_ATHM_WEBHOOK_URL in settings or use admin interface"
    )


def validate_webhook_url(url):
    validator = URLValidator(schemes=["https"])
    validator(url)
    return url
