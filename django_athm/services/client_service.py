from django_athm.models import Client
from django_athm.utils import normalize_phone_number


class ClientService:
    @staticmethod
    def get_or_update(
        phone_number: str | None, name: str | None = "", email: str | None = ""
    ) -> Client | None:
        phone = normalize_phone_number(phone_number)
        # Evertec uses 0 for undisclosed phone numbers.
        if not phone.strip("0"):
            return None
        details = {
            key: value for key, value in (("name", name), ("email", email)) if value
        }
        client, _ = Client.objects.update_or_create(
            phone_number=phone, defaults=details
        )
        return client
