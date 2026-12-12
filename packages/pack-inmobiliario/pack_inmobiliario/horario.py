"""Horario en que se pueden mandar mensajes de marketing (HU-INMO-22). Lógica pura, sin BD.

Los avisos de marketing (alertas de coincidencias y reenganche) solo se EMITEN dentro de la ventana de contacto de Colombia:
lunes a viernes de 7:00 a 19:00, sábados de 8:00 a 15:00, nunca domingos ni festivos (Ley 2300 de 2023, que la
Superintendencia Financiera aplica también a mensajes publicitarios; el alcance exacto está por confirmar con el abogado,
HU-GTM-02). La ventana se evalúa en la zona horaria del negocio.

`pack_subscriptions` tiene su propio cálculo para la cobranza y un pack no importa de otro (invariante 5): esta copia es la del
marketing de la vertical. Los festivos siguen la Ley 51 de 1983 (fijos, trasladados al lunes, y los que dependen de la Pascua).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ZONA_POR_DEFECTO = "America/Bogota"
# día de la semana (0 = lunes) → (desde, hasta); el `hasta` queda excluido. El domingo no tiene ventana.
VENTANA: dict[int, tuple[time, time]] = {
    **{d: (time(7, 0), time(19, 0)) for d in range(5)},
    5: (time(8, 0), time(15, 0)),
}


def zona_valida(nombre: str | None) -> ZoneInfo:
    """La zona del negocio; con una inválida o vacía, la de Colombia (un dato mal escrito no puede tumbar el cron)."""
    try:
        return ZoneInfo(nombre or ZONA_POR_DEFECTO)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(ZONA_POR_DEFECTO)


def _pascua(anio: int) -> date:
    a = anio % 19
    b, c = divmod(anio, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    mes, dia = divmod(h + m - 7 * n + 114, 31)
    return date(anio, mes, dia + 1)


def _al_lunes(dia: date) -> date:
    return dia + timedelta(days=(7 - dia.weekday()) % 7)


def festivos_co(anio: int) -> frozenset[date]:
    """Festivos nacionales de Colombia en `anio`."""
    fijos = [
        date(anio, 1, 1),
        date(anio, 5, 1),
        date(anio, 7, 20),
        date(anio, 8, 7),
        date(anio, 12, 8),
        date(anio, 12, 25),
    ]
    trasladables = [
        date(anio, 1, 6), date(anio, 3, 19), date(anio, 6, 29), date(anio, 8, 15),
        date(anio, 10, 12), date(anio, 11, 1), date(anio, 11, 11),
    ]  # fmt: skip
    pascua = _pascua(anio)
    semana_santa = [pascua - timedelta(days=3), pascua - timedelta(days=2)]
    de_pascua = [
        pascua + timedelta(days=d) for d in (39, 60, 68)
    ]  # Ascensión, Corpus Christi, Sagrado Corazón
    return frozenset(fijos + semana_santa + [_al_lunes(d) for d in trasladables + de_pascua])


def en_horario(ahora: datetime, zona: ZoneInfo) -> bool:
    """`True` si `ahora` (con zona) cae dentro de la ventana de contacto en la zona del negocio."""
    local = ahora.astimezone(zona)
    if local.date() in festivos_co(local.year):
        return False
    ventana = VENTANA.get(local.weekday())
    return ventana is not None and ventana[0] <= local.time() < ventana[1]
