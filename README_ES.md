# django-athm

![Build Status](https://github.com/django-athm/django-athm/actions/workflows/test.yaml/badge.svg)
![readthedocs](https://app.readthedocs.org/projects/django-athm/badge/?version=latest)
[![codecov](https://codecov.io/github/django-athm/django-athm/graph/badge.svg?token=n1uO3iKBPG)](https://codecov.io/github/django-athm/django-athm)
![PyPI - Python Version](https://img.shields.io/pypi/pyversions/django-athm)
![PyPI - Django Version](https://img.shields.io/pypi/djversions/django-athm)
[![PyPI version](https://img.shields.io/pypi/v/django-athm.svg)](https://pypi.org/project/django-athm/)
[![Publicado en Django Packages](https://img.shields.io/badge/Published%20on-Django%20Packages-0c3c26)](https://djangopackages.org/packages/p/django-athm/)
[![Packaged with uv](https://img.shields.io/badge/package_manager-uv-blue.svg)](https://github.com/astral-sh/uv)
![License badge](https://img.shields.io/github/license/django-athm/django-athm.svg)

Integración de Django para pagos con ATH Móvil (principal sistema de pago electrónico en Puerto Rico).

_Ver este README en inglés: [README.md](/README.md)_

## Propósito Principal

El servidor firma los datos del pedido. Al recibir un webhook, Django verifica la transacción con ATH Móvil antes de actualizar el pago. Para reembolsar, el saldo debe coincidir con el de ATH Business.

## Características

- **Manejo de webhooks** con idempotencia
- **Persistencia de transacciones** con reembolsos y registros de clientes para auditoría completa
- **Interfaz Django Admin de solo lectura** con acciones de reembolso y configuración de webhooks
- **Django Signals** para eventos del ciclo de vida de pagos (completado, cancelado, expirado, reembolsado)
- **Reconciliación de transacciones** mediante el comando de gestión `athm_sync`
- **Template tag opcional de botón de pago** con JavaScript sin dependencias para integración rápida

## Requisitos

- Python 3.11 - 3.15
- Django 5.2.20 - 6.1

## Instalación

```bash
pip install django-athm
```

Agregar a `INSTALLED_APPS`:

```python
INSTALLED_APPS = [
    # ...
    "django_athm",
]
```

Guarda los tokens de la aplicación ATH Móvil Business en variables de entorno y léelos en la configuración de Django.

```python
import os

DJANGO_ATHM_PUBLIC_TOKEN = os.environ["DJANGO_ATHM_PUBLIC_TOKEN"]
DJANGO_ATHM_PRIVATE_TOKEN = os.environ["DJANGO_ATHM_PRIVATE_TOKEN"]
```

Incluir URLs:

```python
# urls.py
from django.urls import include, path

urlpatterns = [
    # ...
    path("athm/", include("django_athm.urls")),
]
```

Ejecutar migraciones:

```bash
python manage.py migrate django_athm
```

El botón de pago opcional requiere sesiones del lado del servidor, protección CSRF y archivos estáticos de Django. Ejecuta `python manage.py collectstatic` al desplegar. Usa GNU gettext para compilar las traducciones si instalas desde el código fuente.

**Antes de entregar un pedido**, verifica la referencia, el estado y el total con ATH Móvil y con el pedido registrado en tu servidor. Configura un `order_id` estable y único para impedir solicitudes duplicadas al recargar la página. Evertec no documenta una firma para los webhooks, por lo que un aviso o una redirección por sí solos no demuestran el pago.

## Quick Start (con el `templatetag` incluído)

### 1. Crear un view con configuración de pago

```python
# views.py
from django.shortcuts import render

def checkout(request):
    athm_config = {
        "total": 25.00,
        "subtotal": 23.36,
        "tax": 1.64,
        "metadata_1": "orden-123",
        "items": [
            {"name": "Artículo", "price": 23.36, "quantity": 1}
        ],
        "success_url": "/orden/completed/",
        "failure_url": "/orden/failed/",
    }
    return render(request, "checkout.html", {"ATHM_CONFIG": athm_config})
```

### 2. Agregar el botón de pago a tu template

```django
{% load django_athm %}

<h1>Checkout</h1>
{% athm_button ATHM_CONFIG %}
```

### 3. Manejar pago completado mediante Signals

```python
# signals.py
from django.dispatch import receiver
from django_athm.signals import payment_completed

@receiver(payment_completed)
def handle_payment_completed(sender, payment, **kwargs):
    # Actualizar estado de orden, enviar email de confirmación, etc.
    print(f"Pago {payment.reference_number} completado por ${payment.total}")
```

## Arquitectura

### Sincronización Mediante Webhooks

Al recibir un aviso de pago, Django consulta el pago y la transacción de ATH Business. Un aviso de reembolso actualiza el saldo acumulado. Consulta la [guía de operaciones y recuperación](docs/services.md) antes de habilitar reembolsos.

### Flujo de Pago con botón (Opcional)

Para integración rápida, usa el template tag incluido:

1. **Iniciar**: Usuario hace clic en el botón, backend crea el pago mediante la API de ATH Móvil
2. **Confirmar**: Usuario confirma el pago en la app de ATH Móvil
3. **Autorizar**: Backend autoriza el pago confirmado
4. **Webhook**: ATH Móvil envía evento de completación con detalles finales

```
Usuario hace clic  ->  Backend crea  ->  Usuario confirma  ->  Backend autoriza  ->  Webhook recibido
en botón ATH Móvil     pago (OPEN)       en app (CONFIRM)      pago (COMPLETED)     (detalles finales)
```

También puedes desarollar tu propia interfaz de pago y usar solamente las características de sincronización mediante webhooks.

## Webhooks

### Instalación de Webhooks

**Recomendado: Usar Django Admin** (detecta automáticamente tu URL de webhook):

1. Navegar a **ATH Móvil Webhook Events** en el admin
2. Hacer clic en el botón **Install Webhooks**
3. Verificar la URL detectada automáticamente (editar si es necesario)
4. Hacer clic en submit para registrar con ATH Móvil

**Alternativa: Comando de gestión**

```bash
# Auto-detectar desde el setting DJANGO_ATHM_WEBHOOK_URL
python manage.py install_webhook

# O proveer URL explícita
python manage.py install_webhook https://example.com/athm/webhook/
```

### Reconciliación de Transacciones

Reconcilia datos locales con la API de Transaction Report de ATH Móvil para recuperar webhooks perdidos o cargar datos historicos:

```bash
# Sincronizar transacciones para un rango de fechas
python manage.py athm_sync --from-date 2025-01-01 --to-date 2025-01-31

# Verificar posibles cambios sin modificar la base de datos
python manage.py athm_sync --dry-run --from-date 2025-01-01 --to-date 2025-01-31
```

### Idempotencia de Webhooks

Todos los webhooks se procesan de manera idempotente usando llaves determinísticas basadas en el payload del evento. Los eventos duplicados se detectan e ignoran automáticamente.

### Lógica custom para los Webhooks

Si necesitas alguna lógica específica antes/después del procesamiento de webhook:

```python
from django.contrib.auth.decorators import login_not_required
from django.db import transaction
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django_athm.views import process_webhook_request

@transaction.non_atomic_requests
@login_not_required
@csrf_exempt
@require_POST
def mi_webhook_personalizado(request):
    # Pre-procesamiento (logging, rate limiting, etc.)
    log_webhook(request)

    # Llamar al handler de django-athm (mantiene idempotencia)
    response = process_webhook_request(request)

    # Post-procesamiento (notificaciones, analytics, etc.)
    notificar_equipo()

    return response
```

## Django Admin

El paquete proporciona una interfaz admin de solo lectura:

- **Payments**: Ver todas las transacciones, filtrar por estado/fecha, acción de reembolso masivo
- **Refunds**: Ver registros de reembolsos
- **Clients**: Ver registros de clientes vinculados por número de teléfono
- **Webhook Events**: Ver historial de webhooks, reprocesar eventos fallidos, instalar webhooks

Todos los modelos son de solo lectura para preservar la integridad de datos - los pagos solo pueden ser reembolsados, no editados.

## Configuración del Template Tag Opcional

El template tag `athm_button` es **opcional** - puedes construir tu propia interfaz de pago y usar solamente las características de webhooks.

```python
athm_config = {
    # Requerido
    "total": 25.00,              # Monto del pago (1.00 - 1500.00)

    # Opcional
    "subtotal": 23.36,           # Subtotal para mostrar
    "tax": 1.64,                 # Monto de impuestos
    "metadata_1": "orden-123",   # Campo personalizado (máx 40 caracteres)
    "metadata_2": "cliente-456", # Campo personalizado (máx 40 caracteres)
    "items": [...],              # Lista de objetos de articulo
    "theme": "btn",              # Tema del botón: btn, btn-dark, btn-light
    "lang": "es",                # Idioma: es, en
    "success_url": "/gracias/",  # Redirección en éxito (añade ?reference_number=...&ecommerce_id=...)
    "failure_url": "/fallido/",  # Redirección en falla
}
```

## Signals

Suscríbete a eventos del ciclo de vida de pagos:

```python
from django_athm.signals import (
    payment_completed,  # Pago exitoso (webhook)
    payment_cancelled,  # Pago cancelado (webhook)
    payment_expired,    # Pago expirado (webhook)
    refund_sent,        # Reembolso confirmado por la API
)
```

## Configuración de Desarrollo

Instala [uv](https://docs.astral.sh/uv/getting-started/installation/) y GNU gettext. Las pruebas rápidas usan SQLite.

```bash
uv sync --locked
uv audit --locked
uv run --locked python manage.py compilemessages -i .venv
uv run --locked pytest
uv run --locked ruff check
uv run --locked ruff format --check
```

Para medir la cobertura con Chromium y PostgreSQL, configura una conexión local de prueba con permiso para crear bases de datos. Las pruebas simulan las respuestas de ATH Móvil.

```bash
uv sync --locked --group browser --group postgres
uv run --no-sync playwright install --only-shell chromium
ATHM_TEST_POSTGRES=1 uv run --no-sync pytest --cov
```

## Legal

Este proyecto **no** está afiliado ni endosado por [Evertec, Inc.](https://www.evertecinc.com/) o [ATH Móvil](https://ath.business/).

## Dependencias

- [athm-python](https://github.com/django-athm/athm-python) - Cliente de API de ATH Móvil

## Referencias

- [Documentación de API de ATH Móvil Business](https://github.com/evertec/ATHM-Payment-Button-API)
- [Documentación de los webhooks de ATH Móvil Business](https://github.com/evertec/athmovil-webhooks)

## Feedback

Tienes sugerencias o ideas para mejorar `django-athm`? Nos encantaría escucharte. [Enviar feedback](https://github.com/django-athm/django-athm/issues/new?template=feedback.yml).

## Licencia

Licencia MIT - ver [LICENSE](LICENSE) para detalles.
