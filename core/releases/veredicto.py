"""Veredictos del gate de pass^k de una release candidata (HU-AOS-21, adenda de ADR-0117).

- **Cálculo** (puro): el pass^4 de un procedimiento es la fracción de sus escenarios con
  `pass_k = 1` (modelo de la migración 0058); con 2 o 3 escenarios, ≥ 0,85 equivale a 100 %. Se
  aprueba si cada procedimiento medido llega al umbral y no queda por debajo del de la release
  activa medido con los mismos escenarios (`escenarios_sha256`). Sin valor de la activa, solo
  aplica el umbral.
- **Registro**: en UNA transacción del negocio real, dentro de su `tenant_scope`: `eval_runs`
  (`origen`, `release_id`), sus `eval_results` (`procedure_id`), una fila agregada de
  `usage_ledger` (`kind = 'eval'`, a cargo de la plataforma) y el `release_event` del veredicto
  (`approved` o `rejected`) con su `base_release_id`.
- **Lectura**: el gate solo cree el último veredicto de la release cuyo `base_release_id` es la
  release activa de ahora; uno medido contra otra base cuenta como inexistente.
- **Tope**: lo gastado en el mes en `kind = 'eval'` frente a
  `tenants.settings.evals.tope_usd_mensual` (o `EVAL_TOPE_USD_MENSUAL`).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from core.billing.tipos_de_uso import EVAL
from core.shared.logger import get_logger

log = get_logger(__name__)

UMBRAL = 0.85
K = 4
APROBADO, RECHAZADO = "approved", "rejected"


@dataclass(frozen=True)
class Escenario:
    nombre: str
    k: int
    pass_1: float
    pass_k: float
    ok: bool
    detalle: str = ""
    # Conversación de hasta dos intentos fallidos (dato de la medición, no instrucción): `eval_results.simulator`.
    trazas: tuple[str, ...] = ()


@dataclass(frozen=True)
class Medicion:
    """Lo que midió el corredor para un procedimiento."""

    procedure_id: str
    escenarios: tuple[Escenario, ...]
    escenarios_sha256: str

    @property
    def pass_k(self) -> float:
        if not self.escenarios:
            return 0.0
        return sum(1 for e in self.escenarios if e.pass_k >= 1.0) / len(self.escenarios)


@dataclass(frozen=True)
class Veredicto:
    aprobado: bool
    por_procedimiento: dict[str, dict[str, Any]] = field(default_factory=dict)
    motivo: str = ""


def calcular(
    mediciones: list[Medicion],
    activa: dict[str, dict[str, Any]] | None = None,
    umbral: float = UMBRAL,
) -> Veredicto:
    """`activa`: `por_procedimiento` del último veredicto aprobado de la release activa, o None."""
    por: dict[str, dict[str, Any]] = {}
    fallas: list[str] = []
    for m in sorted(mediciones, key=lambda x: x.procedure_id):
        previo = (activa or {}).get(m.procedure_id)
        referencia = (
            float(previo["pass_k"])
            if previo and previo.get("escenarios_sha256") == m.escenarios_sha256
            else None
        )
        ok = m.pass_k >= umbral and (referencia is None or m.pass_k >= referencia)
        por[m.procedure_id] = {
            "pass_k": round(m.pass_k, 4),
            "activa": referencia,
            "ok": ok,
            "escenarios": len(m.escenarios),
            "escenarios_sha256": m.escenarios_sha256,
        }
        if not ok:
            fallas.append(m.procedure_id)
    if not mediciones:
        return Veredicto(False, {}, "sin_mediciones")
    motivo = "" if not fallas else "bajo_umbral_o_regresion:" + ",".join(fallas)
    return Veredicto(not fallas, por, motivo)


def _fila_de_gasto(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    release_id: uuid.UUID,
    costo_usd: float,
    modelo: str,
    input_tokens: int,
    output_tokens: int,
    run_id: uuid.UUID | None,
    proposito: str,
) -> Any:
    from core.billing.tarifario import TARIFARIO_VIGENTE, trm_vigente
    from core.db.models import UsageLedger

    return UsageLedger(
        tenant_id=tenant_id,
        conversation_id=None,
        turn_id=None,
        connection_id=connection_id,
        release_id=release_id,
        kind=EVAL,
        model=modelo,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_write_tokens=0,  # significado de la 0114 (HU-AOS-35); `kind = eval` no entra al porcentaje
        cost_usd=costo_usd,
        result={"proposito": proposito, **({"run_id": str(run_id)} if run_id else {})},
        # A cargo de la plataforma (decisión del dueño, 2026-10-25): sin créditos del negocio.
        credits=Decimal("0.0"),
        key_mode="platform",
        tarifario_version=TARIFARIO_VIGENTE.version,
        trm_cop=trm_vigente(),
    )


async def registrar_gasto(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    release_id: uuid.UUID,
    *,
    costo_usd: float,
    modelo: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    proposito: str = "gate_fallido",
) -> None:
    """Gasto de una medición que NO llegó a veredicto (falló o cortó el presupuesto): el LLM se pagó
    igual, así que cuenta contra el tope. Exige el `tenant_scope` del negocio."""
    from core.db.session import get_session

    _exigir_scope(tenant_id)
    if costo_usd <= 0 and input_tokens <= 0 and output_tokens <= 0:
        return
    async with get_session() as session:
        session.add(
            _fila_de_gasto(
                tenant_id, connection_id, release_id, costo_usd, modelo or "desconocido", input_tokens, output_tokens, None, proposito
            )
        )


def _exigir_scope(tenant_id: uuid.UUID) -> None:
    from core.shared.tenant import get_current_tenant_id

    if get_current_tenant_id() != tenant_id:
        raise PermissionError("veredicto: fuera del tenant_scope del negocio")


async def registrar(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    release_id: uuid.UUID,
    *,
    base_release_id: uuid.UUID | None,
    tocados: dict[str, str],
    mediciones: list[Medicion],
    veredicto: Veredicto,
    costo_usd: float,
    modelo: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    origen: str = "gate",
    actor: str = "system:gate",
    git_sha: str | None = None,
    sin_medir: list[str] | None = None,
) -> uuid.UUID:
    """Escribe la corrida, sus resultados, el gasto y el evento del veredicto en una transacción.

    Exige el `tenant_scope` del negocio; filtra por `tenant_id` además de RLS."""
    from core.db.models import EvalResult, EvalRun
    from core.db.session import get_session
    from core.releases.build import registrar_evento
    _exigir_scope(tenant_id)
    escenarios = [e for m in mediciones for e in m.escenarios]
    async with get_session() as session:
        intento = int(
            (
                await session.execute(
                    text(
                        "SELECT count(*) FROM release_events WHERE tenant_id = :t AND release_id = :r "
                        "AND type IN ('approved', 'rejected')"
                    ),
                    {"t": tenant_id, "r": release_id},
                )
            ).scalar_one()
        ) + 1
        corrida = EvalRun(
            tenant_id=tenant_id,
            release_id=release_id,
            origen=origen,
            git_ref=git_sha,
            passed=sum(1 for e in escenarios if e.ok),
            total=len(escenarios),
            cost_usd=costo_usd,
            k=K,
            pass_1=(sum(e.pass_1 for e in escenarios) / len(escenarios)) if escenarios else None,
            pass_k=(sum(e.pass_k for e in escenarios) / len(escenarios)) if escenarios else None,
        )
        session.add(corrida)
        await session.flush()
        for m in mediciones:
            for e in m.escenarios:
                session.add(
                    EvalResult(
                        tenant_id=tenant_id,
                        run_id=corrida.id,
                        scenario=e.nombre,
                        ok=e.ok,
                        detail=e.detalle[:2000],
                        k=e.k,
                        pass_1=e.pass_1,
                        pass_k=e.pass_k,
                        procedure_id=m.procedure_id,
                        simulator={"trazas_de_fallos": list(e.trazas)} if e.trazas else None,
                    )
                )
        session.add(
            _fila_de_gasto(
                tenant_id, connection_id, release_id, costo_usd, modelo, input_tokens, output_tokens, corrida.id, "gate"
            )
        )
        await registrar_evento(
            session,
            tenant_id,
            connection_id,
            release_id,
            APROBADO if veredicto.aprobado else RECHAZADO,
            actor,
            {
                "run_id": str(corrida.id),
                "intento": intento,
                "k": K,
                "umbral": UMBRAL,
                "base_release_id": str(base_release_id) if base_release_id else None,
                "git_sha": git_sha,
                "tocados": dict(sorted(tocados.items())[:200]),
                "por_procedimiento": veredicto.por_procedimiento,
                "motivo": veredicto.motivo[:200],
                # Parte 4: procedimientos tocados que no se pudieron medir (sin escenarios o no
                # medibles). Un `approved` no los cubre; la promoción los anota.
                "sin_medir": sorted(set(sin_medir or []))[:200],
            },
        )
        run_id: uuid.UUID = corrida.id
    log.info(
        "release_veredicto",
        release_id=str(release_id),
        aprobado=veredicto.aprobado,
        intento=intento,
        procedimientos=len(mediciones),
    )
    return run_id


async def ultimo(
    session: Any, tenant_id: uuid.UUID, release_id: uuid.UUID, base_release_id: uuid.UUID | None
) -> dict[str, Any] | None:
    """El último veredicto de la release medido contra `base_release_id`, o None."""
    _exigir_scope(tenant_id)
    fila = (
        await session.execute(
            text(
                "SELECT type, data FROM release_events WHERE tenant_id = :t AND release_id = :r "
                "AND type IN ('approved', 'rejected') "
                "AND (data->>'base_release_id') IS NOT DISTINCT FROM :b "
                "ORDER BY created_at DESC LIMIT 1"
            ),
            {"t": tenant_id, "r": release_id, "b": str(base_release_id) if base_release_id else None},
        )
    ).first()
    if fila is None:
        return None
    return {"tipo": fila[0], **dict(fila[1] or {})}


async def de_la_activa(session: Any, tenant_id: uuid.UUID, activa: uuid.UUID) -> dict[str, dict[str, Any]] | None:
    """`por_procedimiento` del último veredicto aprobado de la release activa, o None."""
    _exigir_scope(tenant_id)
    fila = (
        await session.execute(
            text(
                "SELECT data->'por_procedimiento' FROM release_events WHERE tenant_id = :t "
                "AND release_id = :r AND type = 'approved' ORDER BY created_at DESC LIMIT 1"
            ),
            {"t": tenant_id, "r": activa},
        )
    ).scalar_one_or_none()
    return dict(fila) if isinstance(fila, dict) else None


MAX_CADENA = 10


async def consistencia_vigente(session: Any, tenant_id: uuid.UUID, activa: uuid.UUID) -> list[dict[str, Any]]:
    """Consistencia vigente de cada procedimiento de la release activa (adenda HU-AOS-29).

    Recorre la cadena `base_release_id` desde la activa (hasta `MAX_CADENA` versiones). Para cada
    procedimiento vale el último veredicto que lo midió, siempre que ninguna versión posterior lo haya
    vuelto a tocar sin medirlo. Una versión promovida sin veredicto (exenta, gate apagado o forzada)
    no corta la cadena: lo que tocó (`gate_tocados`) queda sin datos y se sigue por `from_release_id`.
    Lo que queda sin medición sale con `pass_k = None` («sin datos»)."""
    from core.releases.cargar import cargar_release

    _exigir_scope(tenant_id)
    release = await cargar_release(session, tenant_id, activa)
    if release is None:
        return []
    pendientes = set(release.procedimientos())
    medidos: dict[str, dict[str, Any]] = {}
    actual: uuid.UUID | None = activa
    vistos: set[uuid.UUID] = set()
    while actual is not None and actual not in vistos and len(vistos) < MAX_CADENA and pendientes:
        vistos.add(actual)
        fila = (
            await session.execute(
                text(
                    "SELECT e.type, e.data, r.number FROM release_events e "
                    "JOIN connection_releases r ON r.tenant_id = e.tenant_id AND r.id = e.release_id "
                    "WHERE e.tenant_id = :t AND e.release_id = :r AND e.type IN ('approved', 'rejected') "
                    "ORDER BY e.created_at DESC LIMIT 1"
                ),
                {"t": tenant_id, "r": actual},
            )
        ).first()
        if fila is None:
            # Promovida sin veredicto (exenta, gate apagado o forzada): lo que tocó queda sin datos y
            # la cadena sigue por la versión que reemplazó.
            promovida = (
                await session.execute(
                    text(
                        "SELECT data FROM release_events WHERE tenant_id = :t AND release_id = :r "
                        "AND type = 'promoted' ORDER BY created_at DESC LIMIT 1"
                    ),
                    {"t": tenant_id, "r": actual},
                )
            ).scalar_one_or_none()
            if not isinstance(promovida, dict) or not promovida.get("from_release_id"):
                break
            pendientes -= set(promovida.get("gate_tocados") or {})
            try:
                actual = uuid.UUID(str(promovida["from_release_id"]))
            except ValueError:
                break
            continue
        data = dict(fila[1] or {})
        por = data.get("por_procedimiento") or {}
        for pid in sorted(pendientes & set(por)):
            p = por[pid] or {}
            if p.get("pass_k") is None:
                continue
            medidos[pid] = {
                "pass_k": float(p["pass_k"]),
                "escenarios": int(p.get("escenarios") or 0),
                "medido_en_release_id": actual,
                "medido_en_version": fila[2],
            }
        pendientes -= set(medidos)
        # Lo que esta versión tocó sin medir ya no puede heredar una medición más vieja.
        pendientes -= set(data.get("tocados") or {}) | set(data.get("sin_medir") or [])
        try:
            actual = uuid.UUID(str(data["base_release_id"])) if data.get("base_release_id") else None
        except ValueError:
            actual = None
    salida: list[dict[str, Any]] = []
    for pid in sorted(release.procedimientos()):
        m = medidos.get(pid)
        salida.append(
            {
                "procedure_id": pid,
                "pass_k": m["pass_k"] if m else None,
                "ok": (m["pass_k"] >= UMBRAL) if m else None,
                "escenarios": m["escenarios"] if m else 0,
                "medido_en_release_id": m["medido_en_release_id"] if m else None,
                "medido_en_version": m["medido_en_version"] if m else None,
            }
        )
    return salida


async def tope_del_mes(session: Any, tenant_id: uuid.UUID, ahora: datetime | None = None) -> tuple[float, float]:
    """`(gastado, tope)` en USD del mes en curso en evals del negocio."""
    _exigir_scope(tenant_id)
    from core.config import get_settings

    ahora = ahora or datetime.now(UTC)
    inicio = ahora.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    gastado = (
        await session.execute(
            text(
                "SELECT coalesce(sum(cost_usd), 0) FROM usage_ledger "
                "WHERE tenant_id = :t AND kind = :k AND created_at >= :i"
            ),
            {"t": tenant_id, "k": EVAL, "i": inicio},
        )
    ).scalar_one()
    ajuste = (
        await session.execute(
            text("SELECT settings->'evals'->>'tope_usd_mensual' FROM tenants WHERE id = :t"), {"t": tenant_id}
        )
    ).scalar_one_or_none()
    try:
        tope = float(ajuste) if ajuste is not None else float(get_settings().eval_tope_usd_mensual)
    except (TypeError, ValueError):
        tope = float(get_settings().eval_tope_usd_mensual)
    return float(gastado or 0), tope
