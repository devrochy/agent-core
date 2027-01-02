"""Versiones livianas de una foto (ADR-0085, adenda 2026-12-23, HU-CRM-30).

Al subir una foto de un perfil con `versiones`, el controlador guarda además una copia de cada lado de `LADOS`, en WebP
y sin metadatos, junto a la original: `<original>.v320.webp` y `<original>.v1080.webp`. El nombre sale de la key de la
original, así que no hay tabla. El sufijo es reservado: una versión nunca es la foto de un producto.

Si la original no es JPEG ni PNG, guarda también `<original>.canal.jpg`: la copia que se envía al cliente, porque no todos
los canales admiten WebP o GIF como foto.

La foto la sube un usuario: se abren solo cuatro formatos y las dimensiones se revisan antes de descomprimir.
"""

from __future__ import annotations

import asyncio
import io
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from core.almacenamiento.perfiles import MIME_JPEG, MIME_PNG, PERFILES, StorageInvalido, tipo_de
from core.shared.logger import get_logger

if TYPE_CHECKING:
    from PIL import Image

log = get_logger(__name__)

LADO_MINI = 320  # listas
LADO_GRANDE = 1080  # vitrina y ficha
LADOS = (LADO_MINI, LADO_GRANDE)
CANAL = 0  # no es un lado: identifica la copia JPEG para los canales, de hasta `LADO_GRANDE`

MAX_PIXELES = 50_000_000
_FORMATOS = ("JPEG", "PNG", "WEBP", "GIF")
# Los que pueden ser una animación. Un JPEG con varias imágenes (MPO, de celular) es una foto normal.
_ANIMABLES = frozenset({"PNG", "WEBP", "GIF"})
_CALIDAD = 80
_CALIDAD_CANAL = 85
_SUFIJO_LIVIANA = re.compile(r"\.v\d+\.webp$", re.IGNORECASE)
_SUFIJO_CANAL = ".canal.jpg"

# Una foto grande ocupa cientos de MB al abrirse: de a una por proceso.
_turno = asyncio.Semaphore(1)
_ESPERA_TURNO_S = 10


def key_de_version(key: str, lado: int) -> str:
    return f"{key}{_SUFIJO_CANAL}" if lado == CANAL else f"{key}.v{lado}.webp"


def necesita_copia_canal(key: str) -> bool:
    """`True` si la original no es JPEG ni PNG, los formatos que todos los canales admiten como foto."""
    return tipo_de(key) not in (MIME_JPEG, MIME_PNG)


def tiene_sufijo_de_version(key: str) -> bool:
    """`True` si el nombre es de una versión, sin mirar la carpeta."""
    return _SUFIJO_LIVIANA.search(key) is not None or key.lower().endswith(_SUFIJO_CANAL)


def es_version(key: str) -> bool:
    """`True` si la `key` es una versión liviana: por el sufijo y por la carpeta de un perfil que las genera.

    La copia para los canales no cuenta: conserva la vigencia y la caché de las originales."""
    partes = key.split("/")
    carpetas = {p.carpeta for p in PERFILES.values() if p.versiones}
    return len(partes) == 3 and partes[1] in carpetas and _SUFIJO_LIVIANA.search(key) is not None


@contextmanager
def _abierta(contenido: bytes) -> Iterator[Image.Image]:
    """La imagen abierta, sin descomprimir y con sus dimensiones revisadas."""
    from PIL import Image

    try:
        imagen = Image.open(io.BytesIO(contenido), formats=_FORMATOS)
    except Image.DecompressionBombError as exc:
        raise _muy_grande() from exc
    except MemoryError:
        raise
    except Exception as exc:  # un archivo hostil puede hacer fallar al lector de muchas formas
        raise _ilegible() from exc
    with imagen:
        if imagen.width * imagen.height > MAX_PIXELES:
            raise _muy_grande()
        yield imagen


def _ilegible() -> StorageInvalido:
    return StorageInvalido("imagen_ilegible", "No pudimos leer la imagen. Prueba con otra foto.")


def _muy_grande() -> StorageInvalido:
    return StorageInvalido(
        "imagen_muy_grande", f"La imagen es demasiado grande. El máximo es {MAX_PIXELES // 1_000_000} megapíxeles."
    )


def revisar(contenido: bytes) -> None:
    """Lanza `StorageInvalido` si no es una imagen legible o pasa del límite. No la descomprime."""
    with _abierta(contenido):
        pass


def crear(contenido: bytes) -> dict[int, bytes]:
    """`{lado: webp}` de una foto, más la copia JPEG en `CANAL` si no es JPEG ni PNG. No amplía una más pequeña.

    De una animación, solo la chica y la copia JPEG, con su primer cuadro.

    Lanza `StorageInvalido` si no se puede leer completa."""
    from PIL import ImageOps

    with _abierta(contenido) as imagen:
        animada = imagen.format in _ANIMABLES and bool(getattr(imagen, "is_animated", False))
        lados = (LADO_MINI,) if animada else LADOS
        para_canal = imagen.format in ("WEBP", "GIF")
        mayor = LADO_GRANDE if para_canal else max(lados)
        icc = None if imagen.mode == "CMYK" else imagen.info.get("icc_profile")
        try:
            # De mayor a menor: la chica sale de la grande y no de la original. En un JPEG, `thumbnail` además lee
            # la imagen ya reducida, que ocupa mucha menos memoria.
            actual = imagen if imagen.format in ("JPEG", "MPO") else _en_color(imagen)
            actual.thumbnail((mayor, mayor))
            actual = _en_color(ImageOps.exif_transpose(actual))
        except MemoryError:
            raise
        except Exception as exc:
            raise _ilegible() from exc
    salida: dict[int, bytes] = {}
    if para_canal:
        salida[CANAL] = _jpeg(actual, icc)
    for lado in sorted(lados, reverse=True):
        actual.thumbnail((lado, lado))
        destino = io.BytesIO()
        actual.save(destino, "WEBP", quality=_CALIDAD, icc_profile=icc, exif=b"", xmp=b"")
        salida[lado] = destino.getvalue()
    return salida


def _jpeg(imagen: Image.Image, icc: bytes | None) -> bytes:
    """La imagen en JPEG, sin metadatos y con fondo blanco donde era transparente."""
    from PIL import Image

    if imagen.mode == "RGBA":
        fondo = Image.new("RGB", imagen.size, "white")
        fondo.paste(imagen, mask=imagen.getchannel("A"))
        imagen = fondo
    destino = io.BytesIO()
    # `comment` vacío: sin él, Pillow copia el comentario de un GIF.
    imagen.save(destino, "JPEG", quality=_CALIDAD_CANAL, icc_profile=icc, exif=b"", xmp=b"", comment=b"")
    return destino.getvalue()


def _en_color(imagen: Image.Image) -> Image.Image:
    """En RGB, o RGBA si tiene transparencia."""
    if imagen.mode in ("RGB", "RGBA"):
        return imagen
    if imagen.mode.startswith("I"):  # PNG gris de 16 bits: `convert` lo dejaría blanco
        imagen = imagen.convert("I").point(lambda v: v / 256).convert("L")
    transparente = "A" in imagen.getbands() or "transparency" in imagen.info
    return imagen.convert("RGBA" if transparente else "RGB")


async def crear_con_turno(contenido: bytes) -> dict[int, bytes]:
    """`crear` en un hilo y de a una. `{}` si no hubo turno a tiempo o faltó memoria: la foto se guarda igual."""
    try:
        await asyncio.wait_for(_turno.acquire(), _ESPERA_TURNO_S)
    except TimeoutError:
        log.warning("foto_sin_versiones", motivo="sin_turno", bytes=len(contenido))
        return {}
    tarea = asyncio.create_task(asyncio.to_thread(crear, contenido))
    # El turno se suelta cuando el hilo termina, no cuando se cancela la petición: el hilo sigue ocupando memoria.
    tarea.add_done_callback(_soltar_turno)
    try:
        return await asyncio.shield(tarea)
    except StorageInvalido:
        raise
    except Exception as exc:
        log.warning("foto_sin_versiones", motivo=type(exc).__name__, bytes=len(contenido))
        return {}


def _soltar_turno(tarea: asyncio.Task[dict[int, bytes]]) -> None:
    _turno.release()
    if not tarea.cancelled():
        tarea.exception()  # ya se atendió, o la petición se canceló: que asyncio no avise de un error sin leer


def escribir(original: Path, versiones: dict[int, bytes]) -> int:
    """Guarda las versiones junto a la original y devuelve cuántas quedaron. Un fallo se registra y no se propaga.

    Si la original se borró mientras tanto, borra lo que escribió: una versión nunca sobrevive a su foto."""
    escritas = 0
    for lado, contenido in versiones.items():
        destino = original.with_name(key_de_version(original.name, lado))
        temporal = destino.with_name(f".{destino.name}.{uuid.uuid4().hex}.tmp")
        try:
            temporal.write_bytes(contenido)
            temporal.replace(destino)
            escritas += 1
        except OSError as exc:
            temporal.unlink(missing_ok=True)
            log.warning("foto_version_no_guardada", lado=lado, motivo=type(exc).__name__)
    if escritas and not original.is_file():
        borrar_de(original)
        return 0
    return escritas


def borrar_de(original: Path) -> None:
    """Borra las versiones de una foto. Va después de borrar la original (ver `escribir`)."""
    for lado in (*LADOS, CANAL):
        original.with_name(key_de_version(original.name, lado)).unlink(missing_ok=True)


def faltantes(original: Path) -> list[int]:
    lados = (*LADOS, CANAL) if necesita_copia_canal(original.name) else LADOS
    return [lado for lado in lados if not original.with_name(key_de_version(original.name, lado)).is_file()]
