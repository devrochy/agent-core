"""Los colores de un logo, contados en sus píxeles (HU-TDA-14). El logo nunca se le manda a la IA."""

from __future__ import annotations

import colorsys
import threading
from collections import Counter
from functools import lru_cache
from pathlib import Path

from core.shared.logger import get_logger

from .contraste import contraste

log = get_logger(__name__)

MAX_COLORES = 5
_LADO = 128
_MAX_PIXELES = 16_000_000  # abierto ocupa 4 bytes por pixel: hasta 64 MB
_FORMATOS = ("JPEG", "PNG", "WEBP")
_PASO = 24  # tonos más parecidos que esto son el mismo color
_NEGRO = "#0d0d0d"
_MINIMO = 0.02  # menos del 2 % del logo es borde o ruido


def _distancia(a: tuple[int, int, int], b: tuple[int, int, int]) -> int:
    return max(abs(x - y) for x, y in zip(a, b, strict=True))


def _neutro(rgb: tuple[int, int, int]) -> bool:
    """Blanco, negro o gris: casi siempre es el fondo o las letras, no el color de la marca."""
    _, saturacion, valor = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))
    return saturacion < 0.15 or valor < 0.12


def _rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def neutro(color: str) -> bool:
    return _neutro(_rgb(color))


def parecidos(a: str, b: str) -> bool:
    """Si dos portadas de estos colores se confunden a primera vista."""
    return _distancia(_rgb(a), _rgb(b)) <= 2 * _PASO


def se_pierde_en_oscuro(ruta: Path) -> bool:
    """Si es un logo sin fondo propio con alguna parte oscura, como sus letras: sobre un fondo oscuro no se leería."""
    return bool((c := _del_logo(ruta)) and _sin_fondo(ruta) and any(contraste(x, _NEGRO) < 3 for x in c))


_de_a_uno = threading.Lock()


def del_logo(ruta: Path) -> list[str]:
    """Hasta cinco colores `#rrggbb`: primero los vivos, del que más ocupa al que menos. Vacío si no se puede leer."""
    return list(_del_logo(ruta))


@lru_cache(maxsize=512)  # la ruta lleva el negocio y la huella de la imagen: el mismo archivo da siempre lo mismo
def _del_logo(ruta: Path) -> tuple[str, ...]:
    with _de_a_uno:  # abrir varias imágenes grandes a la vez dejaría sin memoria al proceso
        return tuple(_contar(ruta))


@lru_cache(maxsize=512)
def _sin_fondo(ruta: Path) -> bool:
    """Si alguna esquina es transparente. Solo se llama con una imagen que ya se pudo leer."""
    from PIL import Image

    with _de_a_uno, Image.open(ruta, formats=_FORMATOS) as imagen:
        if "A" not in imagen.getbands() and "transparency" not in imagen.info:
            return False
        alfa = imagen.convert("RGBA").getchannel("A")
    x, y = alfa.width - 1, alfa.height - 1
    return any(alfa.getpixel(p) < 128 for p in ((0, 0), (x, 0), (0, y), (x, y)))  # type: ignore[operator]


def _contar(ruta: Path) -> list[str]:
    from PIL import Image

    try:
        with Image.open(ruta, formats=_FORMATOS) as imagen:
            if imagen.width * imagen.height > _MAX_PIXELES:
                return []
            imagen.draft("RGB", (_LADO * 2, _LADO * 2))  # un JPEG se lee ya reducido
            chica = imagen.convert("RGBA")
        chica.thumbnail((_LADO, _LADO), Image.Resampling.BOX)
        datos = chica.tobytes()
    except Exception as exc:  # un archivo hostil puede hacer fallar al lector de muchas formas
        log.warning("tienda_logo_sin_colores", error=type(exc).__name__)
        return []
    cuenta: Counter[tuple[int, int, int]] = Counter()
    for i in range(0, len(datos), 4):
        if datos[i + 3] >= 200:
            cuenta[(datos[i], datos[i + 1], datos[i + 2])] += 1
    grupos: list[tuple[tuple[int, int, int], int]] = []
    for color, n in cuenta.most_common():
        for j, (centro, total) in enumerate(grupos):
            if _distancia(centro, color) <= _PASO:
                grupos[j] = (centro, total + n)
                break
        else:
            if len(grupos) < 64:
                grupos.append((color, n))
    minimo = sum(cuenta.values()) * _MINIMO
    grandes = sorted((g for g in grupos if g[1] >= minimo), key=lambda g: (_neutro(g[0]), -g[1]))
    return [f"#{r:02x}{g:02x}{b:02x}" for (r, g, b), _ in grandes[:MAX_COLORES]]
