"""Notas de voz del chat web: entrada del visitante y entrega de la respuesta (ADR-0234).

El visitante es anónimo y cada audio cuesta (conversión y transcripción): todo lo que llega se acota antes de gastar.

- **Entrada:** el navegador graba en WebM (Chrome, Firefox) o MP4 (Safari). El contenedor se reconoce por sus bytes y
  se convierte a OGG/Opus mono cortado a `MAX_SEGUNDOS`: WebM no trae la duración y no se puede cobrar sin ella. Los
  bytes cruzan por Redis hasta la ingesta común, como en `waweb` (ADR-0196).
- **Salida:** la nota se entrega por el mismo `visitor_id` que lee la conversación, nunca con una URL firmada: el
  backend puede no ser alcanzable desde el navegador y la firma vence.
"""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import tempfile
import uuid
from pathlib import Path

from sqlalchemy import select

from core.almacenamiento import abrir, carpeta_de, firmas
from core.billing.creditos import alcanza
from core.billing.enforcement import QuotaExceeded
from core.db.models import AppSettings, Message
from core.db.session import get_session
from core.media.config import MediaConfigError, resolve_audio_config
from core.media.duracion import duracion_ogg_opus
from core.media.waweb_media import PREFIJO_CHAT_WEB
from core.memory.working import get_redis
from core.security import rate_limit
from core.shared.logger import get_logger
from core.shared.tenant import current_tenant_slug, get_current_tenant_id

log = get_logger(__name__)

MAX_SEGUNDOS = 60
MAX_BYTES = 2 * 1024 * 1024
_MIN_SEGUNDOS = 0.4
MIME_SALIDA = "audio/ogg"
MEDIA_PREFIX = PREFIJO_CHAT_WEB
_MEDIA_TTL_S = 3600

# Cupos propios, además de los del chat: un audio cuesta más que un texto. Por visitante y por widget; no por IP,
# porque la landing reenvía las peticiones desde su servidor y todos los visitantes comparten la suya.
_VISITANTE_LIMITE, _VISITANTE_VENTANA_S = 10, 600
_WIDGET_LIMITE, _WIDGET_VENTANA_S = 120, 3600

_FFMPEG_TIMEOUT_S = 15
# Conversiones a la vez por proceso: el audio de un anónimo no puede ocupar toda la CPU de la API.
_conversiones = asyncio.Semaphore(2)
_ESPERA_TURNO_S = 10


class AudioInvalido(ValueError):
    """El archivo no es una grabación que se pueda usar."""


class AudioOcupado(RuntimeError):
    """No hubo turno para convertir a tiempo: que lo intente de nuevo."""


def _contenedor(datos: bytes) -> str | None:
    """Demuxer de ffmpeg según los primeros bytes. Se fija a mano: sin sondeo no hay listas ni formatos raros."""
    if datos.startswith(b"\x1aE\xdf\xa3"):
        return "matroska"
    if datos.startswith(b"OggS"):
        return "ogg"
    if datos[4:8] == b"ftyp":
        return "mov"
    return None


def _a_ogg(datos: bytes, demuxer: str) -> bytes:
    # Archivo temporal y no tubería: el MP4 de Safari puede traer su índice al final.
    with tempfile.NamedTemporaryFile(suffix=".audio") as archivo:
        archivo.write(datos)
        archivo.flush()
        proceso = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1",
                "-protocol_whitelist", "file,pipe", "-f", demuxer,
                # Un MP4 puede apuntar a otros archivos del disco: nunca se siguen.
                *(("-enable_drefs", "0") if demuxer == "mov" else ()), "-i", archivo.name,
                # `asetpts`: el corte cuenta muestras, no las marcas de tiempo que trae el archivo.
                "-map", "0:a:0", "-af", "asetpts=N/SR/TB", "-t", str(MAX_SEGUNDOS), "-ac", "1", "-ar", "48000",
                "-c:a", "libopus", "-b:a", "24k", "-f", "ogg", "pipe:1",
            ],
            capture_output=True,
            timeout=_FFMPEG_TIMEOUT_S,
            env={"PATH": os.environ.get("PATH", "")},  # procesa archivos de anónimos: sin las llaves del servicio
        )
    return proceso.stdout if proceso.returncode == 0 else b""


async def normalizar(datos: bytes) -> bytes:
    """La grabación en OGG/Opus, de `MAX_SEGUNDOS` como mucho. Lanza `AudioInvalido` o `AudioOcupado`."""
    demuxer = _contenedor(datos)
    if demuxer is None:
        raise AudioInvalido("formato")
    try:
        await asyncio.wait_for(_conversiones.acquire(), _ESPERA_TURNO_S)
    except TimeoutError as exc:
        raise AudioOcupado from exc
    try:
        ogg = await asyncio.to_thread(_a_ogg, datos, demuxer)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("chat_web_audio_conversion_fallida", motivo=type(exc).__name__, bytes=len(datos))
        raise AudioInvalido("conversion") from exc
    finally:
        _conversiones.release()
    segundos = duracion_ogg_opus(ogg)
    if segundos < _MIN_SEGUNDOS:
        raise AudioInvalido("vacio")
    if segundos > MAX_SEGUNDOS + 1:
        raise AudioInvalido("largo")
    return ogg


async def excede_cupo(key: str, visitante: str) -> bool:
    """True si el visitante o el widget agotaron sus notas de voz. `visitante` es el hash del id, nunca el id."""
    # Primero el visitante: uno que ya está cortado no gasta el cupo de los demás. Sin Redis no se transcribe.
    return await rate_limit.hit(
        rate_limit.Bucket(f"rl:web_chat:audio_visitante:{key}:{visitante}", _VISITANTE_LIMITE, _VISITANTE_VENTANA_S),
        name="web_chat_audio_visitante",
        fail_closed=True,
    ) or await rate_limit.hit(
        rate_limit.Bucket(f"rl:web_chat:audio_widget:{key}", _WIDGET_LIMITE, _WIDGET_VENTANA_S),
        name="web_chat_audio_widget",
        fail_closed=True,
    )


async def disponible() -> bool:
    """¿El negocio del `tenant_scope` puede escuchar audios? Si no, el widget no ofrece el micrófono."""
    try:
        async with get_session() as session:
            ajustes = (
                await session.execute(
                    select(AppSettings).where(
                        AppSettings.tenant_id == get_current_tenant_id(), AppSettings.deleted_at.is_(None)
                    )
                )
            ).scalar_one_or_none()
        return resolve_audio_config(ajustes).enabled
    except MediaConfigError:
        return False
    except Exception as exc:  # ruta pública: sin traza; el chat de texto sigue
        log.warning("chat_web_audio_disponible_error", error=type(exc).__name__)
        return False


async def con_saldo(tenant_id: uuid.UUID) -> bool:
    """¿Le quedan créditos al negocio? La transcripción corre antes que el freno del turno (ADR-0208)."""
    try:
        async with get_session() as session:
            await alcanza(session, tenant_id, 1)
    except QuotaExceeded:
        return False
    return True


async def dejar_en_redis(tenant_id: uuid.UUID, external_message_id: str, ogg: bytes) -> dict[str, object]:
    """Guarda los bytes para la ingesta y devuelve el descriptor que viaja en el stream."""
    clave = f"{MEDIA_PREFIX}{tenant_id}:{external_message_id}"
    await get_redis().set(clave, base64.b64encode(ogg).decode("ascii"), ex=_MEDIA_TTL_S)
    return {"type": MIME_SALIDA, "redis_key": clave, "bytes": len(ogg)}


def estado(message: Message) -> str | None:
    """`listo`, `pendiente` (la voz se está creando) o None si el mensaje no trae audio."""
    tipo = message.media_type or ""
    if tipo == "audio/tts":
        return "pendiente" if message.status == "queued" else None
    return "listo" if tipo.startswith("audio/") and message.media_url else None


async def archivo(message: Message) -> Path | None:
    """Ruta del audio, siempre dentro de la carpeta de media del negocio del `tenant_scope`."""
    valor = message.media_url or ""
    # La nota saliente guarda su URL firmada. La firma dice qué archivo es aunque ya venciera: aquí autoriza la
    # conversación del visitante, no la URL.
    key = firmas.verificar(valor.rsplit("/", 1)[-1], ahora=0) if valor.startswith(("http://", "https://")) else valor
    slug = await current_tenant_slug()
    if not key or not slug:
        return None
    return abrir(key, dentro_de=carpeta_de("media", slug))


async def texto_de_respaldo(message: Message) -> str | None:
    """El texto de una nota que no se pudo crear, salvo que el mismo turno ya lo haya mandado escrito."""
    texto = message.content or message.media_transcription
    if message.direction != "outbound" or not texto:
        return None
    if message.turn_id is not None:
        async with get_session() as session:
            escritos = (
                await session.execute(
                    select(Message.content)
                    .where(
                        Message.tenant_id == message.tenant_id,
                        Message.conversation_id == message.conversation_id,
                        Message.turn_id == message.turn_id,
                        Message.direction == "outbound",
                        Message.id != message.id,
                        Message.content != "",
                        Message.deleted_at.is_(None),
                    )
                )
            ).scalars()
            # Una respuesta larga sale en varias burbujas: cada una es un trozo del texto completo.
            if any(e.strip() and e.strip() in texto for e in escritos):
                return None
    return texto


__all__ = [
    "MAX_BYTES",
    "MAX_SEGUNDOS",
    "MEDIA_PREFIX",
    "MIME_SALIDA",
    "AudioInvalido",
    "AudioOcupado",
    "archivo",
    "con_saldo",
    "dejar_en_redis",
    "disponible",
    "estado",
    "excede_cupo",
    "normalizar",
    "texto_de_respaldo",
]
