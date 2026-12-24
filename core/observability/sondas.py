"""Sondas de la plataforma como gauges (ADR-0188), solo en el proceso de la API.

Una tarea asyncio mide cada `INTERVALO_S` y deja los valores en `_valores`; los
`ObservableGauge` solo leen ese dict cuando el lector exporta (cada 60 s). Así el callback del SDK,
que corre en el hilo del lector, nunca toca la base ni Redis, y Grafana no se conecta a Postgres.

| Gauge | Etiquetas | Fuente |
|---|---|---|
| `agentcore_dlq_length` | — | DLQ del inbound sin las entradas sembradas por los escenarios de prueba (`dlq_pendientes`) |
| `agentcore_inbound_pending` | — | entregados sin ack + sin entregar (`lag`) del grupo del orquestador en `agent_core:inbound` |
| `agentcore_worker_heartbeat_age_seconds` | — | edad de `worker:heartbeat`; ausente = `9999` |
| `agentcore_dependency_up` | `component` (db, redis) | `SELECT 1` y `PING` (las sondas de `/healthz/deep`) |
| `agentcore_cron_failures_24h` | `job` (nombre de la tarea) | ejecuciones fallidas de las últimas 24 h, del servicio de crons (`crons_service.fallos_24h`) |
| `agentcore_feedback_bandeja_pendientes` | `estado` (recibido, en_revision) | reportes de clientes sin decidir, entre negocios (`feedback_pendientes()`, SECURITY DEFINER, HU-FB-04) |
| `referrals_overdue_oldest_age_seconds` | — | edad de la fila `en_espera` vencida más vieja que no espera por tope o ciclo (`referral_salud()`, HU-REF-16); 0 si no hay |
| `referrals_gift_pending_oldest_age_seconds` | — | edad del regalo del referido `pendiente` más viejo; 0 si no hay |
| `referrals_inconsistent_rows` | — | referidos cuyo estado no coincide con el abono (`referral_salud()`) |
| `referrals_program_active` | — | 1 si el programa está encendido (configuración del vendedor, medida aparte de `referral_salud()`): apagado congela las filas, y sus alertas no deben saltar |

Un pack agrega la suya con `registrar` (el core no conoce las tablas de los packs): se mide en la misma pasada y con el
mismo tope.

Solo con `AGENT_CORE_ROLE=api` y `OTEL_METRICS_ENABLED=true`: un solo proceso mide (worker, beat y
conector no repiten las series) y, apagadas las métricas, no hay consultas extra. Si una medición
falla, ese valor queda sin dato (el gauge no emite) salvo `dependency_up`, que pasa a 0.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

from core.config import get_settings
from core.observability import salud
from core.observability.metricas_negocio import _etiqueta
from core.shared.logger import get_logger

log = get_logger(__name__)

INTERVALO_S = 30.0
TOPE_S = 5.0
LATIDO_AUSENTE_S = 9999.0
GRUPO_INBOUND = "orchestrator-group"

_valores: dict[str, Any] = {
    "dlq": None,
    "inbound": None,
    "latido": None,
    "deps": {},
    "crons": {},
    "feedback": {},
    "referidos": None,
    "referidos_activo": None,
}
_ESTADOS_PENDIENTES = ("recibido", "en_revision")
_de_packs: dict[str, Callable[[], Awaitable[float]]] = {}


# ---------------------------------------------------------------------------- mediciones
async def _dlq() -> int:
    from core.orchestrator.consumer import dlq_pendientes

    return await dlq_pendientes(salud._redis())


async def _inbound_pendiente() -> int:
    from core.gateway.webhooks import INBOUND_STREAM

    for grupo in await salud._redis().xinfo_groups(INBOUND_STREAM):
        if grupo.get("name") == GRUPO_INBOUND:
            return int(grupo.get("pending") or 0) + int(grupo.get("lag") or 0)
    return 0


async def _latido() -> float:
    edad = await salud.edad_del_latido()
    return LATIDO_AUSENTE_S if edad is None else edad


async def _crons_fallidos() -> dict[str, int]:
    from core.admin.crons_service import fallos_24h

    return await fallos_24h()


async def _feedback_pendientes() -> dict[str, int]:
    from sqlalchemy import text

    from core.db.session import get_session

    async with get_session() as session:
        filas = (await session.execute(text("SELECT estado, n FROM feedback_pendientes()"))).all()
    # Los dos estados siempre: una bandeja vacía es 0, no una serie que desaparece.
    return {**dict.fromkeys(_ESTADOS_PENDIENTES, 0), **{f.estado: int(f.n) for f in filas}}


async def _referidos() -> dict[str, float]:
    """Edad de lo atascado e inconsistencias. Sin `tenant_scope`: `referral_salud()` es definer y devuelve solo números."""
    from sqlalchemy import text

    from core.db.session import get_session

    async with get_session() as session:
        fila = (await session.execute(text("SELECT vencida_s, regalo_pendiente_s, inconsistentes FROM referral_salud()"))).one()
    return {
        "overdue": float(fila.vencida_s or 0),
        "gift": float(fila.regalo_pendiente_s or 0),
        "inconsistent": float(fila.inconsistentes or 0),
    }


async def _referidos_activo() -> float:
    """1 si el programa está encendido. Aparte de la salud: una configuración que falla no apaga la alerta crítica."""
    from core.referrals import programa
    from core.referrals.consumidores import vendedor_del_programa

    vendedor = await vendedor_del_programa()
    return 1.0 if vendedor is not None and await programa.activo(vendedor) else 0.0


async def _con_tope(nombre: str, medicion: Any) -> Any:
    try:
        return await asyncio.wait_for(medicion(), timeout=TOPE_S)
    except Exception as exc:  # el detalle no sale de aquí: solo el tipo
        log.warning("sonda_fallo", sonda=nombre, error_type=type(exc).__name__)
        return None


async def medir() -> None:
    dlq, inbound, latido, crons, feedback, referidos, ref_activo, db, redis = await asyncio.gather(
        _con_tope("dlq", _dlq),
        _con_tope("inbound", _inbound_pendiente),
        _con_tope("latido", _latido),
        _con_tope("crons", _crons_fallidos),
        _con_tope("feedback", _feedback_pendientes),
        _con_tope("referidos", _referidos),
        _con_tope("referidos_activo", _referidos_activo),
        salud._medir("db", salud.sonda_db),
        salud._medir("redis", salud.sonda_redis),
    )
    _valores["dlq"] = dlq
    _valores["inbound"] = inbound
    _valores["latido"] = latido
    if crons is not None:
        # Un cron que ya no corrió en 24 h queda en 0 (no desaparece) para que la alerta se resuelva.
        _valores["crons"] = {**dict.fromkeys(_valores["crons"], 0), **crons}
    _valores["feedback"] = feedback or {}
    # None si la medición falló: el gauge no emite (no inventa un 0 ni uno «sano»).
    _valores["referidos"] = referidos
    _valores["referidos_activo"] = ref_activo
    propias = dict(_de_packs)
    for nombre, valor in zip(propias, await asyncio.gather(*(_con_tope(n, m) for n, m in propias.items())), strict=True):
        _valores[nombre] = valor
    _valores["deps"] = {"db": 1 if db == salud.OK else 0, "redis": 1 if redis == salud.OK else 0}


# ------------------------------------------------------------------------------- gauges
def _uno(clave: str) -> Iterable[Observation]:
    valor = _valores.get(clave)
    return [] if valor is None else [Observation(valor)]


def _observar_dlq(_opciones: CallbackOptions) -> Iterable[Observation]:
    return _uno("dlq")


def _observar_inbound(_opciones: CallbackOptions) -> Iterable[Observation]:
    return _uno("inbound")


def _observar_latido(_opciones: CallbackOptions) -> Iterable[Observation]:
    return _uno("latido")


def _observar_deps(_opciones: CallbackOptions) -> Iterable[Observation]:
    return [Observation(v, {"component": k}) for k, v in dict(_valores["deps"]).items()]


def _observar_crons(_opciones: CallbackOptions) -> Iterable[Observation]:
    return [Observation(v, {"job": _etiqueta(k)}) for k, v in dict(_valores["crons"]).items()]


def _observar_feedback(_opciones: CallbackOptions) -> Iterable[Observation]:
    return [Observation(v, {"estado": _etiqueta(k)}) for k, v in dict(_valores.get("feedback") or {}).items()]


def _referido(clave: str) -> Iterable[Observation]:
    valores = _valores.get("referidos")
    return [] if valores is None else [Observation(valores[clave])]


def _referido_activo() -> Iterable[Observation]:
    valor = _valores.get("referidos_activo")
    return [] if valor is None else [Observation(valor)]


def _observar_ref_vencida(_opciones: CallbackOptions) -> Iterable[Observation]:
    return _referido("overdue")


def _observar_ref_regalo(_opciones: CallbackOptions) -> Iterable[Observation]:
    return _referido("gift")


def _observar_ref_inconsistentes(_opciones: CallbackOptions) -> Iterable[Observation]:
    return _referido("inconsistent")


def _observar_ref_activo(_opciones: CallbackOptions) -> Iterable[Observation]:
    return _referido_activo()


_meter = metrics.get_meter("agent-core")


def registrar(metrica: str, medicion: Callable[[], Awaitable[float]], *, unidad: str, descripcion: str) -> None:
    """Suma el gauge de un pack. Repetirlo (recarga del pack) solo cambia la medición."""
    nuevo = metrica not in _de_packs
    _de_packs[metrica] = medicion
    if nuevo:
        _meter.create_observable_gauge(metrica, [lambda _o: _uno(metrica)], unit=unidad, description=descripcion)


_meter.create_observable_gauge("agentcore_dlq_length", [_observar_dlq], description="Entradas en la DLQ del inbound")
_meter.create_observable_gauge(
    "agentcore_inbound_pending", [_observar_inbound], description="Mensajes entrantes sin procesar (pendientes + sin entregar)"
)
_meter.create_observable_gauge(
    "agentcore_worker_heartbeat_age_seconds",
    [_observar_latido],
    unit="s",
    description="Segundos desde el último latido del worker (9999 = sin latido)",
)
_meter.create_observable_gauge(
    "agentcore_dependency_up", [_observar_deps], description="1 si la dependencia responde, 0 si no"
)
_meter.create_observable_gauge(
    "agentcore_cron_failures_24h", [_observar_crons], description="Ejecuciones fallidas de cada cron en 24 h"
)
_meter.create_observable_gauge(
    "agentcore_feedback_bandeja_pendientes",
    [_observar_feedback],
    description="Reportes de clientes sin decidir, por estado",
)
_meter.create_observable_gauge(
    "referrals_overdue_oldest_age_seconds",
    [_observar_ref_vencida],
    unit="s",
    description="Segundos de la fila de referidos en espera vencida más vieja (sin las que esperan por tope o ciclo)",
)
_meter.create_observable_gauge(
    "referrals_gift_pending_oldest_age_seconds",
    [_observar_ref_regalo],
    unit="s",
    description="Segundos del regalo pendiente al referido más viejo",
)
_meter.create_observable_gauge(
    "referrals_inconsistent_rows",
    [_observar_ref_inconsistentes],
    description="Referidos cuyo estado no coincide con el abono",
)
_meter.create_observable_gauge(
    "referrals_program_active", [_observar_ref_activo], description="1 si el programa de referidos está encendido"
)


# --------------------------------------------------------------------------------- bucle
async def bucle() -> None:
    while True:
        try:
            await medir()
        except Exception as exc:  # una vuelta rota no apaga las sondas
            log.warning("sondas_vuelta_fallo", error_type=type(exc).__name__)
        await asyncio.sleep(INTERVALO_S)


def arrancar() -> asyncio.Task[None] | None:
    """Lanza el bucle si este proceso es la API y las métricas están encendidas; si no, `None`."""
    settings = get_settings()
    if settings.agent_core_role != "api" or not settings.otel_metrics_enabled:
        return None
    log.info("sondas_arrancadas", intervalo_s=INTERVALO_S)
    return asyncio.create_task(bucle())
