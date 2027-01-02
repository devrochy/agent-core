"""Audios que llegaron con el asistente en pausa (ADR-0151, enmienda 2026-12-22).

En pausa la nota de voz se guarda sin transcribir: no se gasta en algo que quizá conteste una persona.
Al reanudar, el primer turno transcribe las que nadie contestó y se las muestra al agente.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update

from core.almacenamiento import abrir, carpeta_de
from core.db.models import Message, utcnow
from core.db.session import get_session
from core.media import ingesta
from core.media.errors import MediaProviderError
from core.memory import working as working_memory
from core.shared.logger import get_logger
from core.shared.tenant import current_tenant_slug, get_current_tenant_id

log = get_logger(__name__)

MAX_AUDIOS = 5
VENTANA = timedelta(days=7)
# Ya se intentó y no hay texto: no se vuelve a pagar por el mismo audio.
SIN_TEXTO = ""
_RECLAMO_TTL_S = 300


@dataclass(slots=True)
class _Pendiente:
    id: uuid.UUID
    content: str
    media_type: str
    media_url: str


async def _buscar(conversation_id: uuid.UUID) -> list[_Pendiente]:
    """Las notas de voz sin transcribir que llegaron después de la última respuesta (del agente o de una
    persona), de la más vieja a la más nueva. Lo ya contestado no se transcribe."""
    tenant_id = get_current_tenant_id()
    ultima_respuesta = (
        select(func.max(Message.created_at))
        .where(
            Message.tenant_id == tenant_id,
            Message.conversation_id == conversation_id,
            Message.direction == "outbound",
            Message.deleted_at.is_(None),
        )
        .scalar_subquery()
    )
    async with get_session() as session:
        filas = (
            await session.execute(
                select(Message.id, Message.content, Message.media_type, Message.media_url)
                .where(
                    Message.tenant_id == tenant_id,
                    Message.conversation_id == conversation_id,
                    Message.direction == "inbound",
                    Message.deleted_at.is_(None),
                    Message.media_type.like("audio/%"),
                    Message.media_url.is_not(None),
                    Message.media_transcription.is_(None),
                    Message.created_at > utcnow() - VENTANA,
                    Message.created_at > func.coalesce(ultima_respuesta, utcnow() - VENTANA),
                )
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(MAX_AUDIOS)
            )
        ).all()
    return [_Pendiente(f.id, f.content or "", f.media_type, f.media_url) for f in reversed(filas)]


async def _reclamar(clave: str) -> bool:
    """Dos turnos a la vez no pagan el mismo audio. Sin Redis se sigue: es peor no entender al cliente."""
    try:
        return bool(await working_memory.get_redis().set(clave, "1", nx=True, ex=_RECLAMO_TTL_S))
    except Exception:
        log.warning("audio_pendiente_reclamo_fallo", exc_info=True)
        return True


async def _guardar_texto(message_id: uuid.UUID, texto: str) -> None:
    async with get_session() as session:
        await session.execute(
            update(Message)
            .where(
                Message.id == message_id,
                Message.tenant_id == get_current_tenant_id(),
                Message.media_transcription.is_(None),
            )
            .values(media_transcription=texto)
        )


async def _completar_uno(
    pendiente: _Pendiente, conversation_id: uuid.UUID, app_settings: Any, carpeta: str
) -> str | None:
    """Transcribe y guarda enseguida: lo ya pagado no se pierde si otro audio falla o vence el turno."""
    clave = f"media:pausa:{get_current_tenant_id()}:{pendiente.id}"
    if not await _reclamar(clave):
        return None
    texto = await _transcribir(pendiente, conversation_id, app_settings, carpeta)
    if texto is not None:
        await _guardar_texto(pendiente.id, texto)
    return texto


async def _transcribir(
    pendiente: _Pendiente, conversation_id: uuid.UUID, app_settings: Any, carpeta: str
) -> str | None:
    """El texto del audio, `SIN_TEXTO` si no se entiende, o None si no se pudo intentar."""
    ruta = abrir(pendiente.media_url, dentro_de=carpeta)
    if ruta is None:
        return None
    try:
        resultado = await ingesta.transcribir_guardado(
            contenido=await asyncio.to_thread(ruta.read_bytes),
            mime_type=pendiente.media_type,
            media_key=pendiente.media_url,
            conversation_id=conversation_id,
            app_settings=app_settings,
        )
    except MediaProviderError as exc:
        log.warning("audio_pendiente_error", conversation_id=str(conversation_id), code=exc.code)
        return None if exc.transient else SIN_TEXTO
    if resultado.media_transcription:
        return resultado.media_transcription
    return SIN_TEXTO if resultado.decision == "audio_ilegible" else None


async def completar_audios(conversation_id: uuid.UUID, app_settings: Any, latest_message: str) -> str:
    """Transcribe los audios que quedaron de la pausa y devuelve el mensaje del turno.

    Los pone en la memoria de trabajo si está viva (no guarda lo que llegó en pausa); si venció, el
    historial sale de la base y ya los trae. Si el mensaje del turno es la marca de uno de esos audios,
    se cambia por su texto. Nunca tumba el turno: si algo falla, sigue como estaba."""
    try:
        pendientes = await _buscar(conversation_id)
        if not pendientes:
            return latest_message
        slug = await current_tenant_slug()
        if not slug:
            return latest_message
        carpeta = carpeta_de("media", slug)
        textos = await asyncio.gather(
            *(_completar_uno(p, conversation_id, app_settings, carpeta) for p in pendientes),
            return_exceptions=True,
        )
        listos: list[tuple[_Pendiente, str]] = []
        for pendiente, texto in zip(pendientes, textos, strict=True):
            if isinstance(texto, BaseException):
                log.warning("audio_pendiente_fallo", message_id=str(pendiente.id), error=type(texto).__name__)
                continue
            if texto:
                completo = ingesta.texto_para_agente(pendiente.content, pendiente.media_type, texto)
                listos.append((pendiente, completo))
        if listos and listos[-1][0].id == pendientes[-1].id and listos[-1][0].content == latest_message:
            latest_message = listos.pop()[1]
        if listos and await working_memory.get_recent_turns(conversation_id):
            for _, completo in listos:
                await working_memory.append_turn(conversation_id, "user", completo)
        log.info("audios_de_la_pausa", conversation_id=str(conversation_id), encontrados=len(pendientes))
    except Exception:
        log.warning("audios_de_la_pausa_fallo", conversation_id=str(conversation_id), exc_info=True)
    return latest_message


__all__ = ["completar_audios"]
