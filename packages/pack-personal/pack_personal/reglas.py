"""Reglas puras de los recordatorios de pago propios (HU-PERS-06). Sin base de datos ni red.

«La IA propone, las reglas deciden»: lo que dicta el modelo (fecha, monto, recurrencia, aviso) se valida aquí y la
moneda la fija el servidor. Las mismas reglas las usan el handler real y el simulador de la prueba del panel.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

RECURRENCIAS = ("ninguna", "semanal", "mensual", "anual")
TITULO_MAXIMO = 120
AVISO_MAXIMO_DIAS = 60
# Por debajo del tope de `numeric(14,2)` y de la restricción de la tabla.
MONTO_MAXIMO = Decimal("999999999999.99")
_CENTAVOS = Decimal("0.01")


class ReglaError(ValueError):
    """Un dato del recordatorio no cumple las reglas; el mensaje se le devuelve al modelo para que lo explique."""


@dataclass(frozen=True)
class Datos:
    titulo: str
    fecha: date
    monto: Decimal | None
    recurrencia: str
    aviso_dias_antes: int


def titulo(valor: Any) -> str:
    texto = " ".join(str(valor or "").split())
    if not texto:
        raise ReglaError("Falta el título: ¿qué pago hay que recordar?")
    if len(texto) > TITULO_MAXIMO:
        raise ReglaError(f"El título es muy largo (máximo {TITULO_MAXIMO} caracteres).")
    return texto


def fecha(valor: Any, *, hoy: date, permitir_pasada: bool = False) -> date:
    try:
        d = date.fromisoformat(str(valor or "").strip())
    except ValueError:
        raise ReglaError("Fecha inválida: usa el formato AAAA-MM-DD.") from None
    if d < hoy and not permitir_pasada:
        raise ReglaError("La fecha no puede ser pasada.")
    return d


def monto(valor: Any) -> Decimal | None:
    """None si no hay monto. Rechaza NaN, infinitos, ceros, negativos y lo que no cabe en `numeric(14,2)`."""
    if valor is None or str(valor).strip() == "":
        return None
    try:
        m = Decimal(str(valor))
    except InvalidOperation:
        raise ReglaError("Monto inválido.") from None
    if not m.is_finite() or m <= 0:
        raise ReglaError("El monto debe ser mayor a cero.")
    m = m.quantize(_CENTAVOS, rounding=ROUND_HALF_UP)
    if m <= 0 or m > MONTO_MAXIMO:
        raise ReglaError("El monto está fuera del rango permitido.")
    return m


def recurrencia(valor: Any) -> str:
    r = str(valor or "ninguna").strip().lower()
    if r not in RECURRENCIAS:
        raise ReglaError("Recurrencia inválida: usa ninguna, semanal, mensual o anual.")
    return r


def aviso(valor: Any) -> int:
    if valor is None or str(valor).strip() == "":
        return 0
    try:
        n = int(str(valor).strip())
    except ValueError:
        raise ReglaError("El aviso previo debe ser un número de días.") from None
    if not 0 <= n <= AVISO_MAXIMO_DIAS:
        raise ReglaError(f"El aviso previo va de 0 a {AVISO_MAXIMO_DIAS} días.")
    return n


def validar(arguments: dict[str, Any], *, hoy: date) -> Datos:
    """Todos los datos de un recordatorio nuevo."""
    return Datos(
        titulo=titulo(arguments.get("titulo")),
        fecha=fecha(arguments.get("fecha"), hoy=hoy),
        monto=monto(arguments.get("monto")),
        recurrencia=recurrencia(arguments.get("recurrencia")),
        aviso_dias_antes=aviso(arguments.get("aviso_dias_antes")),
    )


def siguiente_fecha(actual: date, recurrencia_: str, dia_ancla: int) -> date | None:
    """La próxima ocurrencia tras `actual` (HU-PERS-07 la usa al avisar). None si no se repite. Un mensual del 31
    cae el último día de los meses cortos y vuelve al 31 cuando el mes lo tiene (`dia_ancla`)."""
    if recurrencia_ == "semanal":
        return actual + timedelta(days=7)
    if recurrencia_ in ("mensual", "anual"):
        meses = 1 if recurrencia_ == "mensual" else 12
        indice = actual.year * 12 + (actual.month - 1) + meses
        anio, mes = divmod(indice, 12)
        mes += 1
        return date(anio, mes, min(dia_ancla, calendar.monthrange(anio, mes)[1]))
    return None
