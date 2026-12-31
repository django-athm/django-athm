from django.apps import AppConfig
from django.conf import settings
from django.core.checks import Tags, Warning, register
from django.utils.translation import gettext_lazy as _


class DjangoAthmAppConfig(AppConfig):
    name = "django_athm"
    verbose_name = _("Django ATH Móvil")


@register(Tags.security, deploy=True)
def check_checkout_sessions(app_configs, **kwargs):
    if settings.SESSION_ENGINE == "django.contrib.sessions.backends.signed_cookies":
        return [
            Warning(
                "Cookie sessions expose ATH Móvil authorization tokens to the browser.",
                hint="Use server-side sessions when using the checkout endpoints.",
                id="django_athm.W001",
            )
        ]
    return []
