"""Contraste WCAG 2.x entre colores `#rrggbb` y el color cercano que sí cumple."""

from __future__ import annotations

from collections.abc import Sequence

AA_TEXTO = 4.5
_PASOS = 100


def _rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _luminancia(color: str) -> float:
    def canal(valor: int) -> float:
        c = valor / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (canal(v) for v in _rgb(color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contraste(a: str, b: str) -> float:
    """Relación de contraste, de 1 a 21."""
    claro, oscuro = sorted((_luminancia(a), _luminancia(b)), reverse=True)
    return (claro + 0.05) / (oscuro + 0.05)


def cumple(color: str, fondos: Sequence[str], minimo: float = AA_TEXTO) -> bool:
    return all(contraste(color, f) >= minimo for f in fondos)


def mezclar(color: str, destino: int, t: float) -> str:
    """`color` llevado una fracción `t` hacia el negro (0) o el blanco (255)."""
    return "#" + "".join(f"{round(c + (destino - c) * t):02x}" for c in _rgb(color))


def color_cercano(color: str, fondos: Sequence[str], minimo: float = AA_TEXTO) -> str | None:
    """El primer color que cumple contra todos los `fondos` al oscurecer o aclarar `color`.

    `None` si ninguno cumple: los fondos son tan distintos entre sí que ni negro ni blanco se leen en todos."""
    for paso in range(_PASOS + 1):
        for destino in (0, 255):
            candidato = mezclar(color, destino, paso / _PASOS)
            if cumple(candidato, fondos, minimo):
                return candidato
    return None
