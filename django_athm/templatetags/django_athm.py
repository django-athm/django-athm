import json
import logging
from uuid import uuid4

from django import template
from django.core import signing
from django.core.serializers.json import DjangoJSONEncoder
from django.urls import reverse

from django_athm.constants import (
    BUTTON_COLOR_DEFAULT,
    BUTTON_LANGUAGE_DEFAULT,
    BUTTON_VALID_LANGUAGES,
    BUTTON_VALID_THEMES,
)

logger = logging.getLogger(__name__)

register = template.Library()


@register.inclusion_tag("django_athm/button.html", takes_context=True)
def athm_button(context, config):
    total = config.get("total")
    if total is None:
        raise ValueError("config must include 'total'")

    session = context.request.session
    nonce = session.setdefault("athm_checkout", uuid4().hex)
    details = {
        k: config[k]
        for k in ("total", "subtotal", "tax", "metadata_1", "metadata_2", "items")
        if k in config
    }
    details["order_id"] = str(config.get("order_id", uuid4()))
    checkout = signing.dumps(
        json.loads(json.dumps(details, cls=DjangoJSONEncoder)),
        salt=f"athm.checkout.{nonce}",
        compress=True,
    )

    theme = config.get("theme") or BUTTON_COLOR_DEFAULT
    if theme not in BUTTON_VALID_THEMES:
        logger.warning(
            "Invalid theme '%s', using default '%s'", theme, BUTTON_COLOR_DEFAULT
        )
        theme = BUTTON_COLOR_DEFAULT

    language = config.get("lang") or BUTTON_LANGUAGE_DEFAULT
    if language not in BUTTON_VALID_LANGUAGES:
        logger.warning(
            "Invalid language '%s', using default '%s'",
            language,
            BUTTON_LANGUAGE_DEFAULT,
        )
        language = BUTTON_LANGUAGE_DEFAULT

    csrf_token = context.get("csrf_token", "")

    return {
        "checkout": checkout,
        "success_url": config.get("success_url", ""),
        "failure_url": config.get("failure_url", ""),
        "theme": theme,
        "language": language,
        "poll_interval": 5,
        "max_poll_attempts": 60,
        "initiate_url": reverse("django_athm:initiate"),
        "status_url": reverse("django_athm:status"),
        "authorize_url": reverse("django_athm:authorize"),
        "cancel_url": reverse("django_athm:cancel"),
        "csrf_token": csrf_token,
    }
