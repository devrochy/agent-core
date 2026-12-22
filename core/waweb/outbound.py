"""Drenaje de la cola de salida del connector, con política anti-baneo (ADR-0074).

El `connector` toma un job de `waweb:outbox:<tenant>`, espera un delay humano
(aleatorio entre el mínimo y el máximo de la política del tenant), lo envía por
el socket y publica la respuesta en `waweb:reply:<request_id>` para que el worker
Celery que espera (`core.waweb.handoff.request_send`) reciba el wamid o el error.

El delay y el tope son la mitigación anti-baneo; no son una garantía.
"""

from __future__ import annotations

import asyncio
import json
import random
import uuid
from typing import Any, Protocol

from core.shared.logger import get_logger
from core.waweb import handoff
from core.waweb.handoff import enviado_key, outbox_key, reply_key
from core.waweb.policy import WaWebPolicy

log = get_logger(__name__)


class SendBackend(Protocol):
    """Lo mínimo que el drenaje necesita del socket: la MISMA firma de
    `WaWebSocket.send` (core/waweb/backend.py), que es la que implementa
    `NeonizeSocket`. Antes pedía `send_text(connection_id=...)`, un método
    que el socket real no tiene: el envío fallaba con AttributeError en el
    conector y el reply de error terminaba en la DLQ del worker."""

    async def send(self, *, to: str, text: str, image_url: str | None = None) -> str: ...

    async def send_image(self, *, to: str, image_url: str, caption: str = "") -> str: ...

    async def send_audio(self, *, to: str, audio_url: str, ptt: bool = True) -> str: ...


async def _marcar_enviado(request_id: str, wamid: str) -> None:
    """Best-effort: el mensaje ya salió, un fallo de Redis no puede reportarlo como error."""
    try:
        await handoff.get_redis().set(enviado_key(request_id), str(wamid or ""), ex=handoff.ENVIADO_TTL_S)
    except Exception as exc:
        log.warning("waweb_marca_de_envio_fallida", request_id=request_id, motivo=type(exc).__name__)


async def process_job(
    job: dict[str, Any],
    backend: SendBackend,
    policy: WaWebPolicy,
    *,
    sleep: Any = asyncio.sleep,
    allow: Any = None,
    on_sent: Any = None,
) -> None:
    """Procesa UN job y publica la respuesta. Nunca levanta: el error viaja en el reply.

    `allow` (opcional) se consulta ANTES de enviar: si devuelve False, no se envía
    (kill-switch o tope diario) y se responde el motivo. `on_sent` (opcional) se
    llama tras un envío exitoso para contabilizarlo.
    """
    request_id = str(job.get("request_id", ""))
    try:
        if request_id and (previo := await handoff.get_redis().get(enviado_key(request_id))) is not None:
            # Reintento de un envío que sí salió (la confirmación no llegó a tiempo): no se manda otra vez.
            log.warning("waweb_envio_repetido_omitido", request_id=request_id)
            reply: dict[str, Any] = {"ok": True, "wamid": str(previo)}
        elif allow is not None and not await allow():
            reply = {
                "ok": False,
                "reason": "policy",
                "error": "envíos pausados o tope diario alcanzado",
            }
        else:
            delay_ms = random.randint(policy.send_min_delay_ms, policy.send_max_delay_ms)
            if delay_ms > 0:
                await sleep(delay_ms / 1000)
            to = str(job.get("to", ""))
            if job.get("kind") == "audio" and job.get("audio_url"):
                wamid = await backend.send_audio(
                    to=to,
                    audio_url=str(job.get("audio_url")),
                    ptt=True,
                )
            elif job.get("kind") == "image" and job.get("image_url"):
                wamid = await backend.send_image(
                    to=to,
                    image_url=str(job.get("image_url")),
                    caption=str(job.get("text", "")),
                )
            else:
                wamid = await backend.send(
                    to=to,
                    text=str(job.get("text", "")),
                    image_url=str(job.get("image_url") or "") or None,
                )
            if request_id:
                await _marcar_enviado(request_id, wamid)
            if on_sent is not None:
                await on_sent()
            reply = {"ok": True, "wamid": wamid}
    except Exception as exc:
        reply = {"ok": False, "error": str(exc)[:200]}
    if request_id:
        r = handoff.get_redis()
        await r.rpush(reply_key(request_id), json.dumps(reply))
        await r.expire(reply_key(request_id), handoff.REPLY_TTL_S)


async def drain_once(
    tenant_id: uuid.UUID,
    backend: SendBackend,
    policy: WaWebPolicy,
    *,
    sleep: Any = asyncio.sleep,
    timeout: int = 2,
    allow: Any = None,
    on_sent: Any = None,
) -> bool:
    """Procesa a lo sumo un job pendiente. `True` si procesó algo."""
    popped = await handoff.get_redis().blpop(outbox_key(str(tenant_id)), timeout=timeout)
    if popped is None:
        return False
    _key, raw = popped
    try:
        job = json.loads(raw)
    except (TypeError, ValueError):
        return True
    if isinstance(job, dict):
        await process_job(job, backend, policy, sleep=sleep, allow=allow, on_sent=on_sent)
    return True


async def purge_outbox(tenant_id: uuid.UUID, reason: str) -> int:
    """Vacía la cola de salida y responde error a cada worker que espera.

    Se usa al cerrar la sesión (p. ej. `logged_out`): evita que un envío
    encolado se despache más tarde contra una sesión muerta. Devuelve cuántos
    jobs descartó.
    """
    r = handoff.get_redis()
    key = outbox_key(str(tenant_id))
    purged = 0
    while True:
        raw = await r.lpop(key)
        if raw is None:
            break
        purged += 1
        try:
            job = json.loads(raw)
        except (TypeError, ValueError):
            continue
        request_id = str(job.get("request_id", "")) if isinstance(job, dict) else ""
        if request_id:
            await r.rpush(reply_key(request_id), json.dumps({"ok": False, "error": reason}))
            await r.expire(reply_key(request_id), handoff.REPLY_TTL_S)
    return purged
