"""Qué pasa con el aviso de un recordatorio al crearlo o cambiarlo (HU-PERS-07). Puro.

Si la hora del aviso ya pasó: un pago que no se repite se rechaza (nunca se avisaría), y en uno que se repite se da
por resuelta esta ocurrencia, para que avise en la siguiente.
"""

from __future__ import annotations

from datetime import date, datetime, time, tzinfo

from pack_personal import reglas


def al_programar(
    fecha: date, hora: time, dias_antes: int, recurrencia: str, *, zona: tzinfo, ahora: datetime
) -> datetime | None:
    """El `avisado_para` con el que queda la fila: None si el aviso está por venir."""
    momento = reglas.momento(fecha, hora, dias_antes, zona)
    if momento > ahora:
        return None
    if recurrencia == "ninguna":
        raise reglas.ReglaError(reglas.YA_PASO)
    return momento
