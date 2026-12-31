from django.conf import settings as django_settings


class Settings:
    def __getattr__(self, name):
        if name not in {"PUBLIC_TOKEN", "PRIVATE_TOKEN", "WEBHOOK_URL"}:
            raise AttributeError(name)
        return getattr(django_settings, f"DJANGO_ATHM_{name}", None)


settings = Settings()
