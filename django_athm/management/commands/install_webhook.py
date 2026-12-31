from athm.exceptions import ATHMovilError
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from django_athm.services.payment_service import PaymentService
from django_athm.utils import get_webhook_url, validate_webhook_url


class Command(BaseCommand):
    help = "Register webhook URL with ATH Móvil"

    def add_arguments(self, parser):
        parser.add_argument(
            "url",
            nargs="?",
            help="Webhook URL (uses DJANGO_ATHM_WEBHOOK_URL if not provided)",
        )

    def handle(self, *args, **options):
        try:
            url = validate_webhook_url(options["url"] or get_webhook_url())
        except ValidationError as exc:
            raise CommandError(str(exc)) from exc

        try:
            with PaymentService.get_client() as client:
                client.subscribe_webhook(listener_url=url)
        except ATHMovilError as exc:
            raise CommandError("Failed to install webhook") from exc
        self.stdout.write(self.style.SUCCESS(f"Installed: {url}"))
