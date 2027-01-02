"""Sentry: integración OPCIONAL, mismo patrón que `tracing.py` (OTel) --
sin `SENTRY_ENABLED`/`SENTRY_DSN`, `configure_sentry()` es no-op.

`_before_send` redacta tokens de Meta (`EAA...`) y de bots de Telegram como RED DE ÚLTIMA
INSTANCIA -- el código de este repo ya no debería mandarle un token a
Sentry por construcción (`graph_fetch` solo pone el token en el header
Authorization, nunca en un valor que termine en un evento capturado), pero
un event de excepción puede arrastrar un `locals()` con el token en algún
frame. Esto es la segunda línea de defensa, no la primera.
"""

from __future__ import annotations

import re
from typing import Any

from core.config import get_settings

_META_TOKEN_RE = re.compile(r"EAA[A-Za-z0-9]{20,}")
# Token de un bot de Telegram (`<bot_id>:<secreto>`, ADR-0199): va en la ruta de cada llamada a la Bot API, así que la
# URL de un breadcrumb de httpx o el mensaje de una excepción lo pueden arrastrar.
_TELEGRAM_TOKEN_RE = re.compile(r"\d+:[A-Za-z0-9_-]{30,}")
# Claves que se tapan además de las de sentry-sdk (`token`, `secret`, `password`...), en el
# cuerpo del request y en las variables de cada frame, también dentro de dicts anidados: el
# PIN de verificación en dos pasos de un número viaja en el cuerpo de
# `POST .../numbers/{id}/register` y en locales como `pin`, `previous_pin` o `body` (el modelo
# del request lo lleva como `SecretStr`, que no sale en su repr).
_EXTRA_DENYLIST = [
    "pin",
    "new_pin",
    "previous_pin",
    "app_secret",
    "access_token",
    "verify_token",
    # Embedded Signup (HU-SH-05): el canje lleva `client_secret` y `code` en `params`; el token
    # de app es "app_id|app_secret"; los PIN del wizard viven en `nuevo` y `guardado`.
    "client_secret",
    "code",
    "codigo",
    "content",
    # Datos del pedido anterior que se le pasan al modelo (adenda 2027-01-01 b de ADR-0113).
    "aviso",
    "antes",
    "slots",
    "fields",
    "effective_message",
    "attempt",
    "app_token",
    "input_token",
    "params",
    "nuevo",
    "guardado",
    # Compra en la tienda (HU-TDA-07): contacto del comprador y token de su pedido.
    "buyer_phone",
    "buyer_email",
    "comprador",
    "pedido",
    "perfil",
    "telefono",
    "x-pedido-token",
    # Vista previa de la tienda (HU-TDA-11): quien tenga el token ve una versión sin publicar.
    "x-vista-previa",
    "previa",
    "turnstile_token",
    # Manual de marca de la tienda (HU-TDA-16): el texto y las hojas del documento del negocio.
    "lectura",
    "leida",
    "paginas",
    "contenidos",
    "hojas",
    "limpias",
    "textos",
    # Tools declarativas (HU-AOS-12): headers sensibles y los locales que los llevan (el spec
    # v2 todavía puede tener literales en `extensions.tools`; los secretos de la instalación
    # `core` se descifran en `valores`/`actuales`).
    "authorization",
    "cookie",
    "x-api-key",
    "x_api_key",
    "headers",
    "extensions",
    "secretos",
    "valores",
    "actuales",
    "nuevos",
    "secrets",
    "cuerpo",
    "secretos_enviados",
    "valor",
    "texto",
    "limpios",
    "entrada",
    "data",
    "value",
    "guardado",
    "contenido",
    # Ubicación que comparte el cliente (HU-INMO-02): las coordenadas son PII.
    "ubicacion",
    "ubicación",
    "location",
    "latitude",
    "longitude",
    # Acceso del dueño (ADR-0175): el enlace de un solo uso y lo que lo arma o lo lleva.
    "enlace",
    "inv",
    "nonce",
    "token_nonce",
    # Conector de WhatsApp Web (ADR-0188): el evento entrante y el trabajo de salida llevan el texto y
    # el teléfono del cliente; `qr` es el código de vinculación vigente.
    "event",
    "qr",
    "job",
    "text",
    "sender",
    "jid",
    "to",
    "raw",
    # Canal Telegram (ADR-0199): el token del bot y el secreto del webhook.
    "bot_token",
    "webhook_secret",
    "creds",
    # El webhook de Telegram (y el de Twilio): el cuerpo crudo y el update llevan el texto y el nombre del cliente.
    "raw_body",
    "update_",
    "mensaje",
    "mensajes",
    "caption",
    "first_name",
    "last_name",
    # El teléfono que el cliente comparte por Telegram (ADR-0199 §8).
    "phone_number",
    "contact",
    "shared_phone",
    "telefono",
    # Pack de facturación (ADR-0221): las credenciales del proveedor viajan en `credentials`/`credenciales`
    # (cuerpo del PUT y locales del emisor) antes de sellarse.
    "credentials",
    "credenciales",
    "payload",
    "cambios",
    # Facturas (HU-FAC-03): los datos fiscales del cliente (documento, nombre, correo) y el documento armado.
    "datos",
    "previos",
    "customer_data",
    "doc",
    "cliente",
]
_configured = False


def _redact_meta_tokens(text: str) -> str:
    return _TELEGRAM_TOKEN_RE.sub("[redacted]", _META_TOKEN_RE.sub("[redacted]", text))


def _sin_textos_de_ayuda(event: dict[str, Any]) -> None:
    """Quita del evento lo que pueda llevar la pregunta o la respuesta del chat de ayuda (ADR-0240 §10).

    La lista de claves no alcanza: el texto también va en los mensajes de las excepciones encadenadas. Quedan el tipo,
    el archivo y la línea de cada una.
    """
    peticion = event.get("request") or {}
    url = str(peticion.get("url", ""))
    if "/api/v1/ayuda" not in url and "/api/v1/platform/ayuda" not in url:
        return
    for clave in ("data", "query_string"):
        peticion.pop(clave, None)
    for excepcion in (event.get("exception") or {}).get("values") or []:
        excepcion["value"] = "[redacted]"
        for marco in (excepcion.get("stacktrace") or {}).get("frames") or []:
            marco.pop("vars", None)


def _before_send(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
    import json

    _sin_textos_de_ayuda(event)
    try:
        raw = json.dumps(event)
    except (TypeError, ValueError):
        return event
    redacted = _redact_meta_tokens(raw)
    if redacted == raw:
        return event
    try:
        return json.loads(redacted)
    except (TypeError, ValueError):
        return event


def _event_scrubber():  # type: ignore[no-untyped-def]
    from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber

    return EventScrubber(denylist=[*DEFAULT_DENYLIST, *_EXTRA_DENYLIST], recursive=True)


def configure_sentry() -> None:
    global _configured
    if _configured:
        return
    settings = get_settings()
    if not settings.sentry_enabled or not settings.sentry_dsn:
        return
    import sentry_sdk

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        before_send=_before_send,
        send_default_pii=False,
        event_scrubber=_event_scrubber(),
    )
    _configured = True
