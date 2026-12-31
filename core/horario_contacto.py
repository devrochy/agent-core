"""Horario legal de contacto comercial en el core (HU-GTM-02, ADR-0229 adenda). Lógica pura más un reloj.

Una sola implementación para todo mensaje de **marketing** que sale del core: los avisos de categoría `marketing`
de los packs (`core.gateway.event_notices` → `core.composicion.avisos_de_pack`) y el envío a un segmento
(`core.admin.envios_segmento`). Un pack no tiene que calcular la ventana ni puede importar la de otro.

Ventana: lunes a viernes de 7:00 a 19:00 y sábados de 8:00 a 15:00, nunca domingos ni festivos de Colombia, evaluada
en la zona horaria del negocio (`app_settings.timezone`, por defecto `America/Bogota`). El `to` queda excluido.

Qué pasa fuera de ventana: el mensaje NO se envía ni falla. Se **difiere** hasta la siguiente apertura volviendo a
emitir el mismo evento al outbox con `entregar_desde` (ADR-0107). Se eligió el outbox y no un modo de resultado propio
sin reprogramación porque el outbox ya persiste, es idempotente por `dedupe_key` y sobrevive a un reinicio; un modo
`fuera_de_horario` sin reprogramar perdería el aviso. Al abrir, el evento se evalúa de nuevo: consentimiento, tope
semanal y pausas se miran con el estado de ese momento, no con el de cuando se emitió.

Alcance: las reglas son las de la cobranza (Ley 2300 de 2023, art. 3) y la Superintendencia Financiera las aplica
también a la publicidad. Su alcance exacto sobre marketing por WhatsApp, y si cubre mensajes de utilidad, está por
confirmar con el abogado (HU-GTM-02). Por eso este horario NO se aplica a avisos de utilidad (cobros, recordatorios,
confirmaciones): su comportamiento no cambia. Países distintos de Colombia no tienen festivos conocidos aquí.

Los festivos de Colombia se calculan con la regla de la Ley 51 de 1983 («ley Emiliani»): fijos, trasladados al lunes
siguiente, y los que dependen de la Pascua.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from functools import cache
from zoneinfo import ZoneInfo

from core.shared.tiempo_negocio import ZONA_POR_DEFECTO, zona, zona_del_negocio

# Mismo formato que `business_hours` (core/orchestrator/escalation.py): day = weekday() (0 = lunes ... 6 = domingo),
# horas "HH:MM", el `to` excluido.
VENTANA_LEGAL_CO: tuple[dict[str, object], ...] = (
    *({"day": d, "from": "07:00", "to": "19:00"} for d in range(5)),
    {"day": 5, "from": "08:00", "to": "15:00"},
)

_DIAS_A_BUSCAR = 16


def ahora_utc() -> datetime:
    """Reloj del horario de contacto: un solo punto que los tests reemplazan."""
    return datetime.now(UTC)


def _pascua(anio: int) -> date:
    """Domingo de Pascua (algoritmo anónimo gregoriano)."""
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


@cache
def festivos_co(anio: int) -> frozenset[date]:
    """Festivos nacionales de Colombia en `anio`."""
    fijos = [
        date(anio, 1, 1), date(anio, 5, 1), date(anio, 7, 20), date(anio, 8, 7), date(anio, 12, 8), date(anio, 12, 25),
    ]
    trasladables = [
        date(anio, 1, 6), date(anio, 3, 19), date(anio, 6, 29), date(anio, 8, 15),
        date(anio, 10, 12), date(anio, 11, 1), date(anio, 11, 11),
    ]
    pascua = _pascua(anio)
    semana_santa = [pascua - timedelta(days=3), pascua - timedelta(days=2)]
    de_pascua = [pascua + timedelta(days=d) for d in (39, 60, 68)]  # Ascensión, Corpus, Sagrado Corazón
    return frozenset(fijos + semana_santa + [_al_lunes(d) for d in trasladables + de_pascua])


def es_festivo(dia: date, pais: str = "CO") -> bool:
    if pais != "CO":
        return False  # solo Colombia por ahora; otro país = sin festivos conocidos
    return dia in festivos_co(dia.year)


def en_horario_de_contacto(instante: datetime, tz: str | ZoneInfo | None = None, pais: str = "CO") -> bool:
    """True si `instante` cae dentro de la ventana legal, en la zona del negocio, y no es domingo ni festivo."""
    local = instante.astimezone(tz if isinstance(tz, ZoneInfo) else zona(tz))
    if local.weekday() == 6 or es_festivo(local.date(), pais):
        return False
    hhmm = local.strftime("%H:%M")
    return any(
        r["day"] == local.weekday() and str(r["from"]) <= hhmm < str(r["to"]) for r in VENTANA_LEGAL_CO
    )


def proxima_apertura(instante: datetime, tz: str | ZoneInfo | None = None, pais: str = "CO") -> datetime:
    """`instante` si ya está dentro de la ventana; si no, el próximo instante en que abre, en UTC."""
    if en_horario_de_contacto(instante, tz, pais):
        return instante.astimezone(UTC)
    local = instante.astimezone(tz if isinstance(tz, ZoneInfo) else zona(tz))
    for desplazamiento in range(_DIAS_A_BUSCAR):
        dia = local.date() + timedelta(days=desplazamiento)
        if dia.weekday() == 6 or es_festivo(dia, pais):
            continue
        for desde in sorted(str(r["from"]) for r in VENTANA_LEGAL_CO if r["day"] == dia.weekday()):
            hh, mm = (int(x) for x in desde.split(":"))
            inicio = datetime(dia.year, dia.month, dia.day, hh, mm, tzinfo=local.tzinfo)
            if inicio > local:
                return inicio.astimezone(UTC)
    raise RuntimeError("la ventana de contacto no abre en los próximos 15 días")  # inalcanzable con la ventana fija


async def diferir_hasta(tenant_id: uuid.UUID | None = None) -> datetime | None:
    """Para un envío de marketing del negocio del `tenant_scope`: `None` si puede salir ahora; si no, cuándo abre."""
    ahora = ahora_utc()
    tz = await zona_del_negocio(tenant_id)
    if en_horario_de_contacto(ahora, tz):
        return None
    return proxima_apertura(ahora, tz)


__all__ = [
    "VENTANA_LEGAL_CO",
    "ZONA_POR_DEFECTO",
    "ahora_utc",
    "diferir_hasta",
    "en_horario_de_contacto",
    "es_festivo",
    "festivos_co",
    "proxima_apertura",
]
