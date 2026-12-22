"""Duración de un audio a partir de sus bytes, para registrar el costo de la transcripción.

Las notas de voz de WhatsApp y Telegram son OGG/Opus: la duración sale de la última página, sin
procesos externos. Cualquier otro formato se mide con `ffprobe`, limitado a archivos locales.
"""

from __future__ import annotations

import asyncio
import subprocess
import tempfile

from core.shared.logger import get_logger

log = get_logger(__name__)

_MUESTRAS_OPUS_S = 48_000  # la posición de Opus en OGG siempre va a 48 kHz (RFC 7845)
_FFPROBE_TIMEOUT_S = 10
_SIN_POSICION = 0xFFFF_FFFF_FFFF_FFFF


def duracion_ogg_opus(datos: bytes) -> float:
    """Segundos de un OGG/Opus, o 0.0 si no lo es o está dañado."""
    if not datos.startswith(b"OggS"):
        return 0.0
    cabecera = datos.find(b"OpusHead", 0, 512)
    if cabecera < 0 or cabecera + 12 > len(datos):
        return 0.0
    pre_skip = int.from_bytes(datos[cabecera + 10 : cabecera + 12], "little")
    pagina = datos.rfind(b"OggS")
    while pagina >= 0:
        posicion = datos[pagina + 6 : pagina + 14]
        if len(posicion) == 8 and (valor := int.from_bytes(posicion, "little")) != _SIN_POSICION:
            return max(0.0, (valor - pre_skip) / _MUESTRAS_OPUS_S)
        pagina = datos.rfind(b"OggS", 0, pagina)
    return 0.0


def _con_ffprobe(datos: bytes) -> float:
    with tempfile.NamedTemporaryFile(suffix=".audio") as archivo:
        archivo.write(datos)
        archivo.flush()
        # `-protocol_whitelist file`: el archivo viene del cliente y no puede hacer que se abra una URL.
        proceso = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", archivo.name],
            capture_output=True,
            timeout=_FFPROBE_TIMEOUT_S,
        )
    return max(0.0, float(proceso.stdout.decode().strip()))


async def duracion_de_audio(datos: bytes) -> float:
    """Segundos del audio. 0.0 (con aviso) si no se pudo medir: nunca frena la transcripción."""
    if segundos := duracion_ogg_opus(datos):
        return segundos
    try:
        return await asyncio.to_thread(_con_ffprobe, datos)
    except Exception as exc:
        log.warning("audio_sin_duracion", motivo=type(exc).__name__, bytes=len(datos))
        return 0.0


__all__ = ["duracion_de_audio", "duracion_ogg_opus"]
