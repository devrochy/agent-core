"""Handoff de salida hacia el proceso `connector` por Redis (ADR-0074).

El adaptador corre en el worker Celery; el socket de Neonize vive en el proceso
`connector`. El envío cruza como request/reply:

  worker  --RPUSH waweb:outbox:<tenant>-->  connector (drena con delay anti-baneo)
  worker  <--RPUSH waweb:reply:<rid>------  connector (wamid o error)

Así se preservan el reintento/DLQ y el estado de `Message` de
`core/tasks/outbound_send.py` sin tocar esa tarea.

El protocolo vive en el core (dueño del connector); el paquete de canal
(`agentcore-channel-waweb`) solo mapea `OutboundAdapter.send_text` a
`request_send`.
"""

from __future__ import annotations

import json
import time
import uuid
from contextvars import ContextVar
from typing import Any

from core.shared.logger import get_logger

log = get_logger(__name__)

REPLY_TIMEOUT_S = 45
# El cliente de Redis corta toda lectura a los 5 s (`socket_timeout` por defecto de redis-py 8): un BLPOP más
# largo falla aunque el connector esté enviando, y el reintento mandaba el mismo mensaje otra vez. La espera se
# parte en tramos más cortos que ese corte hasta completar `REPLY_TIMEOUT_S`.
_TRAMO_ESPERA_S = 2
REPLY_TTL_S = 3600  # una respuesta que ya nadie espera no se queda en Redis para siempre
# Marca `envío -> wamid` que deja el connector al enviar. Cubre todos los reintentos de la tarea de salida.
_ENVIADO_PREFIX = "waweb:enviado:"
ENVIADO_TTL_S = 6 * 3600
# Id estable del envío (el de la fila `Message`): lo fija la tarea de salida. Con él, el connector reconoce el
# reintento de algo que ya mandó y contesta con el mismo `wamid`, sin enviarlo otra vez.
clave_de_envio: ContextVar[str | None] = ContextVar("waweb_clave_de_envio", default=None)
_OUTBOX_PREFIX = "waweb:outbox:"
_REPLY_PREFIX = "waweb:reply:"
_QR_PREFIX = "waweb:qr:"
_READY_PREFIX = "waweb:ready:"
_RESET_PREFIX = "waweb:reset:"
READY_TTL_S = 120


class WaWebError(Exception):
    """Falla de envío por el canal waweb (se reintenta como transitoria)."""


class WaWebPolicyBlocked(WaWebError):
    """Rechazo recuperable por la política anti-baneo (pausa o tope diario).

    No es un fallo de envío: el mensaje sigue válido y el worker lo reprograma
    para cuando el envío vuelva a estar permitido (ADR-0103)."""


def outbox_key(tenant_id: str) -> str:
    return f"{_OUTBOX_PREFIX}{tenant_id}"


def enviado_key(request_id: str) -> str:
    return f"{_ENVIADO_PREFIX}{request_id}"


def reply_key(request_id: str) -> str:
    return f"{_REPLY_PREFIX}{request_id}"


def qr_key(tenant_id: str) -> str:
    return f"{_QR_PREFIX}{tenant_id}"


def ready_key(tenant_id: str) -> str:
    return f"{_READY_PREFIX}{tenant_id}"


def reset_key(tenant_id: str) -> str:
    return f"{_RESET_PREFIX}{tenant_id}"


def _redis():  # type: ignore[no-untyped-def]
    from core.memory.working import get_redis

    return get_redis()


def get_redis():  # type: ignore[no-untyped-def]
    """Acceso público al cliente Redis (para el drenaje del connector)."""
    return _redis()


async def _esperar_respuesta(r: Any, request_id: str) -> Any:
    """Espera la respuesta del connector hasta `REPLY_TIMEOUT_S`, en tramos cortos. None si no llegó."""
    limite = time.monotonic() + REPLY_TIMEOUT_S
    while True:
        popped = await r.blpop(reply_key(request_id), timeout=_TRAMO_ESPERA_S)
        if popped is not None or time.monotonic() >= limite:
            return popped


async def request_send(
    *,
    tenant_id: str,
    connection_id: str | None,
    to: str,
    text: str,
    image_url: str | None = None,
    audio_url: str | None = None,
) -> str:
    """Encola un envío y espera el wamid del connector.

    Devuelve el `wamid` (id de mensaje del proveedor). Levanta `WaWebError` si el
    connector rechaza o no responde a tiempo (el caller lo trata como transitorio
    y reintenta con backoff).
    """
    clave = clave_de_envio.get()
    request_id = f"{tenant_id}:{clave}" if clave else uuid.uuid4().hex
    job = {
        "request_id": request_id,
        "connection_id": connection_id or "",
        "to": to,
        "text": text,
        "image_url": image_url or "",
        "audio_url": audio_url or "",
        "kind": "audio" if audio_url else ("image" if image_url else "text"),
    }
    r = _redis()
    if clave and (previo := await r.get(enviado_key(request_id))) is not None:
        # Un intento anterior sí salió y su confirmación se perdió. Se mira antes que la sesión: si el QR se cayó
        # después, el mensaje no puede quedar como fallido cuando el cliente ya lo tiene.
        log.warning("waweb_envio_ya_confirmado", tenant_id=tenant_id, connection_id=connection_id)
        return str(previo)
    if not await is_ready(tenant_id):
        # Fail-fast: sin sesión conectada, mejor reintentar (con backoff) que
        # encolar un envío que se va a quedar colgado 45s.
        raise WaWebError("WhatsApp (waweb) no está conectado para este negocio")
    if clave:
        await r.delete(reply_key(request_id))  # la respuesta tardía de un intento anterior no es la de este
    crudo = json.dumps(job)
    await r.rpush(outbox_key(tenant_id), crudo)
    popped = await _esperar_respuesta(r, request_id)
    if popped is None:
        # Si el connector no lo tomó, se retira de la cola: que no salga después, además del reintento.
        retirado = bool(await r.lrem(outbox_key(tenant_id), 1, crudo))
        log.warning(
            "waweb_send_timeout", tenant_id=tenant_id, connection_id=connection_id, retirado=retirado
        )
        raise WaWebError("El connector de WhatsApp no respondió a tiempo")
    _key, raw = popped
    try:
        reply: dict[str, Any] = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise WaWebError("Respuesta inválida del connector") from exc
    if not reply.get("ok"):
        # El error puede ser del intento anterior, que terminó tarde: si este sigue en cola, se retira.
        await r.lrem(outbox_key(tenant_id), 1, crudo)
        mensaje = str(reply.get("error") or "el connector no pudo enviar")
        if reply.get("reason") == "policy":
            raise WaWebPolicyBlocked(mensaje)
        raise WaWebError(mensaje)
    return str(reply.get("wamid") or "")


async def publish_qr(tenant_id: str, qr: str, ttl_s: int = 240) -> None:
    """Publica el QR vigente para que el panel lo muestre (lo usa el connector).

    El TTL cubre el vencimiento del QR (90 s) más la reconexión: si expira antes
    de que el connector publique el siguiente, el panel muestra "esperando QR"
    aunque el vínculo esté sano.
    """
    await _redis().set(qr_key(tenant_id), qr, ex=ttl_s)


async def read_qr(tenant_id: str) -> str | None:
    value = await _redis().get(qr_key(tenant_id))
    return value if isinstance(value, str) and value else None


async def clear_qr(tenant_id: str) -> None:
    await _redis().delete(qr_key(tenant_id))


async def set_ready(tenant_id: str, ttl_s: int = READY_TTL_S) -> None:
    """Marca la sesión como conectada (el manager la refresca mientras vive)."""
    await _redis().set(ready_key(tenant_id), "1", ex=ttl_s)


async def clear_ready(tenant_id: str) -> None:
    await _redis().delete(ready_key(tenant_id))


async def is_ready(tenant_id: str) -> bool:
    return bool(await _redis().get(ready_key(tenant_id)))


async def request_reset(tenant_id: str, ttl_s: int = 300) -> None:
    """Pide al connector que recicle la sesión (para re-emitir QR).

    La escribe el panel (`reset_session`); el manager la consume, cierra el
    socket sin persistir el directorio de trabajo y el siguiente ciclo de
    `run_session` limpia credenciales (blob y `session.db` local) y publica un
    QR nuevo, aunque la tarea hubiera arrancado con la sesión vinculada. Sin esta señal, un reset con el socket
    vivo no surte efecto (incidente 2026-10-04: el panel no mostraba QR).
    """
    await _redis().set(reset_key(tenant_id), "1", ex=ttl_s)


async def consume_reset(tenant_id: str) -> bool:
    """True (y borra la señal) si el panel pidió reciclar esta sesión."""
    return bool(await _redis().delete(reset_key(tenant_id)))
