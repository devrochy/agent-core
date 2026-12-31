"""Montos dichos en voz alta con la moneda del negocio (ADR-0197).

El sintetizador lee `$15,000` como dólares: el símbolo no dice de qué moneda es. Antes de sintetizar, cada
monto se escribe con el nombre de la moneda («15 mil pesos»). El mensaje escrito no cambia.
"""

from __future__ import annotations

import re

from sqlalchemy import select

from core.db.models import AppSettings
from core.db.session import get_session
from core.shared.dinero import parse_money
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id

log = get_logger(__name__)

# Código → (singular, plural, centavo, centavos).
_NOMBRES = {
    "COP": ("peso", "pesos", "centavo", "centavos"),
    "MXN": ("peso", "pesos", "centavo", "centavos"),
    "USD": ("dólar", "dólares", "centavo", "centavos"),
    "PEN": ("sol", "soles", "céntimo", "céntimos"),
}
_CODIGO = "COP|MXN|USD|PEN"
_PALABRAS = {"peso": None, "dólar": "USD", "dolar": "USD", "sol": "PEN"}

# El número termina en dígito: la coma o el punto que siguen son de la frase.
_NUMERO = r"\d(?:[\d.,]*\d)?"
_MONTO = re.compile(
    rf"(?:(?P<antes>\b(?:{_CODIGO})\s?\$?|\bUS\$|\bS/\.?|\$)\s?(?P<n1>{_NUMERO})|\b(?P<n2>{_NUMERO})(?=\s?(?:{_CODIGO})\b))"
    r"(?:\s?(?P<escala>millones|mill[oó]n|mil)\b)?"
    rf"(?:\s?(?P<despues>{_CODIGO})\b|\s(?:de\s)?(?P<palabra>pesos?|d[oó]lar(?:es)?|sol(?:es)?)\b)?",
    re.IGNORECASE,
)


def _moneda_escrita(monto: re.Match[str]) -> str | None:
    """La moneda que el propio texto dice. `None` = solo `$` (o «pesos»): manda la del negocio."""
    antes = (monto["antes"] or "").upper()
    if monto["despues"]:
        return monto["despues"].upper()
    if monto["palabra"]:
        return _PALABRAS[re.sub(r"(?<=r)es$|(?<=l)es$|s$", "", monto["palabra"].lower())]
    if antes.startswith("US$"):
        return "USD"
    if antes.startswith("S/"):
        return "PEN"
    return antes[:3] if antes[:3] in _NOMBRES else None


def _entero(n: int) -> str:
    """`1850500` → `1 millón 850 mil 500`: sin separadores que el sintetizador lea como decimales."""
    millones, resto = divmod(n, 1_000_000)
    miles, unidades = divmod(resto, 1000)
    partes = []
    if millones:
        partes.append("1 millón" if millones == 1 else f"{_entero(millones)} millones")
    if miles:
        partes.append("mil" if miles == 1 else f"{miles} mil")
    if unidades or not partes:
        partes.append(str(unidades))
    return " ".join(partes)


def montos_hablados(texto: str, moneda: str) -> str:
    """Escribe cada monto como se dice, con `moneda` (la del negocio) donde el texto solo pone `$`."""

    def _decir(monto: re.Match[str]) -> str:
        valor = parse_money(monto["n1"] or monto["n2"])
        if valor is None:
            return monto[0]
        escala = (monto["escala"] or "").lower()
        centavos = round(valor * (1000 if escala == "mil" else 1_000_000 if escala else 1) * 100)
        codigo = _moneda_escrita(monto) or moneda
        uno, varios, centavo, centavos_nombre = _NOMBRES.get(codigo, (codigo, codigo, "centavo", "centavos"))
        entero, fraccion = divmod(centavos, 100)
        # «1 millón de pesos», pero «1 millón 200 mil pesos».
        de = "de " if entero and entero % 1_000_000 == 0 else ""
        dicho = f"{_entero(entero)} {de}{uno if entero == 1 else varios}"
        if fraccion:
            dicho += f" con {fraccion} {centavo if fraccion == 1 else centavos_nombre}"
        return dicho

    return _MONTO.sub(_decir, texto)


async def moneda_del_negocio() -> str:
    """Moneda de Configuración del negocio en curso; COP si no se pudo leer (sin ella se dirían dólares)."""
    try:
        async with get_session() as session:
            moneda = await session.scalar(
                select(AppSettings.currency).where(
                    AppSettings.tenant_id == get_current_tenant_id(), AppSettings.deleted_at.is_(None)
                )
            )
    except Exception:
        log.warning("voice_moneda_ilegible", exc_info=True)
        moneda = None
    return (moneda or "").strip().upper() or "COP"


async def texto_para_voz(texto: str) -> str:
    return montos_hablados(texto, await moneda_del_negocio()) if _MONTO.search(texto) else texto


__all__ = ["moneda_del_negocio", "montos_hablados", "texto_para_voz"]
