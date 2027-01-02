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
# La duración la declara el archivo, que manda el cliente, y de ella sale lo que se le cobra al negocio: se acota a lo
# que cabe en sus bytes (la voz más comprimida usa varios cientos de bytes por segundo) y a un máximo absoluto.
_MIN_BYTES_POR_SEGUNDO = 100
_MAX_DURACION_S = 2 * 3600
# La última posición está al final (una página mide a lo sumo ~64 KB): no se recorre el archivo entero.
_COLA_BYTES = 256 * 1024
_FORMATOS = "ogg,mov,mp3,aac,amr,wav,flac,matroska"  # sin listas de reproducción, que abren otros archivos
_SIN_POSICION = 0xFFFF_FFFF_FFFF_FFFF


def duracion_ogg_opus(datos: bytes) -> float:
    """Segundos de un OGG/Opus, o 0.0 si no lo es o está dañado."""
    if not datos.startswith(b"OggS"):
        return 0.0
    cabecera = datos.find(b"OpusHead", 0, 512)
    if cabecera < 0 or cabecera + 12 > len(datos):
        return 0.0
    pre_skip = int.from_bytes(datos[cabecera + 10 : cabecera + 12], "little")
    datos = datos[-_COLA_BYTES:]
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
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
             "-format_whitelist", _FORMATOS, "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", archivo.name],
            capture_output=True,
            timeout=_FFPROBE_TIMEOUT_S,
        )
    return max(0.0, float(proceso.stdout.decode().strip()))


async def duracion_de_audio(datos: bytes) -> float:
    """Segundos del audio, acotados. 0.0 (con aviso) si no se pudo medir: nunca frena la transcripción."""
    segundos = duracion_ogg_opus(datos)
    if not segundos:
        try:
            segundos = await asyncio.to_thread(_con_ffprobe, datos)
        except Exception as exc:
            log.warning("audio_sin_duracion", motivo=type(exc).__name__, bytes=len(datos))
            return 0.0
    tope = min(len(datos) / _MIN_BYTES_POR_SEGUNDO, _MAX_DURACION_S)
    if not segundos <= tope:  # también descarta un NaN
        log.warning("audio_duracion_acotada", declarada=segundos, tope=tope, bytes=len(datos))
        return tope
    return segundos


__all__ = ["duracion_de_audio", "duracion_ogg_opus"]
