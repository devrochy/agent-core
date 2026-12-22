"""Plan y consumo (lectura): `GET /api/v1/admin/plan`.

Plan activo, consumo por métrica, historial de pagos y catálogo de planes. Desde HU-BILL-05
(D-35, ADR-0142) el consumo trae `agentes` y `colaboradores`, y `credit` el crédito mensual.
Mismos datos que la vista SSR `/admin/plan` (ADR-0045).

Desde HU-SH-04 (ADR-0123) es también el **canal panel** del cobro de la plataforma: muestra el
período que toca pagar (`cobro`) con su referencia, si ya lo pagó el asistente, y
`POST /subscribe` responde 409 `ya_pagado` en vez de cobrar dos veces el mismo período.

Desde HU-BILL-23 (ADR-0209 §4 y §5): `recargas` lista los paquetes de créditos con el precio del plan
vigente, `POST /recargas` devuelve el link de Wompi de un paquete y el historial de pagos distingue las
recargas (`concepto`, `creditos`).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from core.admin.plan_view import (
    billing_payments,
    billing_usage,
    cobro_del_periodo,
    credito_del_mes,
    paquetes_de_recarga,
    subscription_overview_or_none,
)
from core.api.deps import Principal, require
from core.api.errors import ApiError
from core.api.schemas import UsageMetric
from core.billing.features_del_plan import FEATURE_TIENDA
from core.config import get_settings
from core.shared.logger import get_logger

log = get_logger(__name__)

router = APIRouter(prefix="/admin/plan", tags=["admin · plan"])


class PlanInfo(BaseModel):
    id: str
    name: str
    price_cop: int
    is_free: bool
    current: bool
    limits: dict[str, int | None]
    features: dict[str, Any]
    # Crédito mensual de uso del plan (D-35; 1 crédito = COP 10).
    monthly_credits: int | None = None


class CreditByAgent(BaseModel):
    """Créditos del mes de un agente. `agent_id`/`name` null: consumo sin agente (turnos de antes
    del runtime v3 y fees de notas de voz, imágenes y plantillas)."""

    agent_id: uuid.UUID | None = None
    name: str | None = None
    used: float


class PlaygroundCredit(BaseModel):
    """Consumo del playground del panel en el mes del ciclo (D-79, ADR-0208 §15). Es gratis hasta
    `free_limit` créditos; lo que pasa (`charged`) ya está sumado en `used` del crédito y en
    `by_concept.playground`. El playground lo lee para avisar antes de empezar a descontar."""

    used: float
    free_limit: float
    free_remaining: float
    charged: float


class CreditUsage(BaseModel):
    """Crédito mensual del plan (D-35, ADR-0142; medición ADR-0144). `used` en créditos con
    décimas (1 crédito = COP 10), `percent` sin tope de 100 (puede pasarse: hoy solo se avisa).
    `used`/`percent` son `null` si no se pudo medir: el panel muestra «medición pendiente».
    El mes de consumo es `[period_start, period_end)`, alineado con el ciclo de la suscripción."""

    limit: int
    used: float | None = None
    percent: float | None = None
    period_start: datetime | None = None
    period_end: datetime | None = None
    # Desglose por concepto: llm_turn | stt | vision | tts | template_sent | playground (lo cobrado
    # del playground por encima del gratuito, ADR-0208 §15). Suma `used`.
    by_concept: dict[str, float] | None = None
    # Por agente (no por instancia), mayor consumo primero y el renglón sin agente al final.
    # Como mucho `MAX_AGENTES_EN_CREDITO` agentes con nombre; `by_agent_truncated` avisa si hay más.
    by_agent: list[CreditByAgent] | None = None
    by_agent_truncated: bool = False
    # Playground del panel: consumo, gratuito restante y cobrado (null si no se pudo medir).
    playground: PlaygroundCredit | None = None
    # Saldo del ciclo desglosado (HU-BILL-22). `limit`/`percent` siguen siendo del crédito mensual del plan;
    # `balance_percent` es lo usado sobre el saldo total (mes + acumulado + regalos + recargas). Null si no
    # se midió.
    balance: CreditBalance | None = None
    balance_percent: float | None = None


MAX_AGENTES_EN_CREDITO = 50


class CreditBalance(BaseModel):
    """Saldo del ciclo desglosado (ADR-0209 §2 y §5, HU-BILL-22; ADR-0213 §10): el crédito del mes del plan
    más lo acumulado (sobrante de ciclos anteriores, en Premium y Empresarial), las bonificaciones
    («Regalos»: créditos de regalo por reportes aprobados, no vencen) y las recargas. Se gasta en ese
    orden: mes, acumulado (el que vence antes primero), regalos y recargas. `over_balance` es lo consumido por
    encima del saldo (colchón de las conversaciones abiertas, lo absorbe la plataforma). En créditos con
    décimas (1 crédito = COP 10)."""

    total: float
    month: float
    accumulated: float = 0
    # Vencimiento más próximo de lo acumulado que todavía queda (fin del último ciclo en que cuenta).
    accumulated_expires_at: datetime | None = None
    # Créditos de regalo del ciclo («Regalos» en el panel, ADR-0213 §10). Entran en `total`.
    bonuses: float = 0
    top_ups: float = 0
    used_month: float = 0
    used_accumulated: float = 0
    used_bonuses: float = 0
    used_top_ups: float = 0
    over_balance: float = 0


class PlanOverview(BaseModel):
    plan_id: str | None
    plan_name: str
    status: str
    operational: bool
    days_left: int | None
    has_plan: bool


class Payment(BaseModel):
    plan_id: str | None
    amount_cop: float
    status: str
    provider: str | None
    created_at: datetime
    paid_at: datetime | None
    checkout_url: str | None
    # HU-SH-04: referencia del período que cubre (`plat-<slug>-<AAAAMM>`).
    periodo: str | None = None
    # ADR-0209 §5 (HU-BILL-23): `plan` | `recarga`. Una recarga no tiene `periodo` y trae sus `creditos`.
    concepto: str = "plan"
    creditos: float | None = None


class TopUpPackage(BaseModel):
    """Paquete de recarga de créditos con el precio del plan vigente (ADR-0209 §4, D-79): el de lista
    menos `features.descuento_recarga` del plan, en pesos enteros."""

    id: str
    creditos: int
    precio_lista_cop: int
    descuento_pct: int
    precio_cop: int


class Cobro(BaseModel):
    """El período que toca pagar del plan actual (HU-SH-04, ADR-0123)."""

    referencia: str
    inicio: datetime
    fin: datetime
    plan_id: str
    monto_cop: int
    estado: str  # pendiente | pagado
    pagado_por: str | None = None  # asistente | panel
    # Al día: desde cuándo se puede pagar el período siguiente.
    disponible_desde: datetime | None = None


class PlanResponse(BaseModel):
    overview: PlanOverview | None
    usage: list[UsageMetric]
    payments: list[Payment]
    plans: list[PlanInfo]
    cobro: Cobro | None = None
    # Crédito mensual del plan actual (null sin plan o si el plan no define crédito).
    credit: CreditUsage | None = None
    # El negocio lo creó el asistente de SolversHub: su plan se cambia por el asistente.
    plan_por_el_asistente: bool = False
    # Paquetes de recarga que puede comprar (vacío sin suscripción activa o en Free, HU-BILL-23).
    recargas: list[TopUpPackage] = []


def _decima(valor: Any) -> Any:
    return round(valor, 1) if isinstance(valor, float) else valor


@router.get("", response_model=PlanResponse)
async def get_plan(
    principal: Annotated[Principal, Depends(require("plan"))],
) -> PlanResponse:
    from core.billing.plans import get_plan as plan_del_catalogo
    from core.billing.plans import public_plans

    tenant_id = principal.tenant_id
    if tenant_id:
        # Un pago aprobado cuyo evento se perdió se aplica aquí mismo, y los enlaces caducados dejan de verse.
        from core.billing.comprobacion import comprobar_cobros_pendientes

        await comprobar_cobros_pendientes(tenant_id, con_freno=True)
    overview = await subscription_overview_or_none(tenant_id) if tenant_id else None
    usage = await billing_usage(tenant_id, overview) if tenant_id else []
    payments = await billing_payments(tenant_id) if tenant_id else []
    cobro, por_el_asistente = await cobro_del_periodo(tenant_id) if tenant_id else (None, False)
    recargas = await paquetes_de_recarga(tenant_id) if tenant_id else []

    current_plan_id = overview.plan_id if overview else None
    plan_actual = plan_del_catalogo(current_plan_id) if current_plan_id else None
    credito = None
    if plan_actual is not None and plan_actual.monthly_credits is not None:
        limite = plan_actual.monthly_credits
        medido = await credito_del_mes(tenant_id, overview) if tenant_id else None
        if medido is None:
            credito = CreditUsage(limit=limite)
        else:
            con_nombre = [a for a in medido["by_agent"] if a["agent_id"] is not None]
            sin_agente = [a for a in medido["by_agent"] if a["agent_id"] is None]
            agentes = con_nombre[:MAX_AGENTES_EN_CREDITO] + sin_agente
            credito = CreditUsage(
                limit=limite,
                used=round(medido["used"], 1),
                percent=(100.0 if limite <= 0 else round(medido["used"] * 100.0 / limite, 1)),
                period_start=medido["period_start"],
                period_end=medido["period_end"],
                by_concept={k: round(v, 1) for k, v in medido["by_concept"].items()},
                by_agent=[CreditByAgent(**a) for a in agentes],
                by_agent_truncated=len(con_nombre) > MAX_AGENTES_EN_CREDITO,
                playground=PlaygroundCredit(**medido["playground"]) if medido.get("playground") else None,
                balance=CreditBalance(**{k: _decima(v) for k, v in medido["balance"].items()}),
                balance_percent=(
                    100.0
                    if medido["balance"]["total"] <= 0
                    else round(medido["used"] * 100.0 / medido["balance"]["total"], 1)
                ),
            )
    return PlanResponse(
        overview=(
            PlanOverview(
                plan_id=overview.plan_id,
                plan_name=overview.plan_name,
                status=overview.status,
                operational=overview.operational,
                days_left=overview.days_left,
                has_plan=overview.plan_id is not None,
            )
            if overview
            else None
        ),
        usage=[UsageMetric(**u) for u in usage],
        payments=[Payment(**p) for p in payments],
        plans=[
            PlanInfo(
                id=plan.id,
                name=plan.name,
                price_cop=plan.price_cop,
                is_free=plan.is_free,
                current=plan.id == current_plan_id,
                limits=plan.limits,
                features=_features_visibles(plan.features),
                monthly_credits=plan.monthly_credits,
            )
            for plan in public_plans()
        ],
        cobro=Cobro(**cobro) if cobro else None,
        credit=credito,
        plan_por_el_asistente=por_el_asistente,
        recargas=[TopUpPackage(**r) for r in recargas],
    )


def _features_visibles(features: dict[str, Any]) -> dict[str, Any]:
    """Sin `tienda` mientras la plataforma la tenga apagada: el panel pinta cada feature que recibe (HU-TDA-01)."""
    if get_settings().tienda_enabled:
        return features
    return {clave: valor for clave, valor in features.items() if clave != FEATURE_TIENDA}


class SubscribeRequest(BaseModel):
    plan_id: str


class SubscribeResponse(BaseModel):
    checkout_url: str


@router.post("/subscribe", response_model=SubscribeResponse)
async def subscribe_to_plan(
    payload: SubscribeRequest,
    principal: Annotated[Principal, Depends(require("plan", write=True))],
) -> SubscribeResponse:
    """Link de pago del período que toca pagar (plan actual) o de un plan nuevo.

    409 `ya_pagado`: ese período ya está pagado (por el panel o por el asistente).
    409 `cambio_en_el_asistente`: el negocio lo creó el asistente; su plan se cambia ahí."""
    from core.billing.checkout import CambioDePlanEnElAsistente, PeriodoYaPagado, start_subscription
    from core.billing.plans import get_plan

    if get_plan(payload.plan_id) is None:
        raise ApiError.bad_request("Plan desconocido.", "unknown_plan")

    try:
        checkout_url = await start_subscription(payload.plan_id)
    except (PeriodoYaPagado, CambioDePlanEnElAsistente) as exc:
        raise ApiError(409, exc.code, str(exc)) from exc
    except Exception as exc:
        log.exception("plan_subscribe_failed", plan=payload.plan_id)
        # El detalle (respuesta del proveedor, ids) va al log, no al cliente.
        raise ApiError(502, "checkout_failed", "No se pudo iniciar el pago. Intenta de nuevo en unos minutos.") from exc
    if checkout_url is None:
        raise ApiError.bad_request(
            "La pasarela de pago no está configurada.", "checkout_unavailable"
        )
    return SubscribeResponse(checkout_url=checkout_url)


class TopUpRequest(BaseModel):
    paquete: str


@router.post("/recargas", response_model=SubscribeResponse)
async def comprar_recarga(
    payload: TopUpRequest,
    principal: Annotated[Principal, Depends(require("plan", write=True))],
) -> SubscribeResponse:
    """Link de pago de un paquete de recarga de créditos (ADR-0209 §4, HU-BILL-23). Mismo permiso que
    `POST /subscribe`. El precio lo arma el servidor con el descuento del plan vigente.

    400 `unknown_package`: paquete desconocido.
    409 `recarga_no_disponible`: sin suscripción activa o en Free.
    409 `recarga_bajo_minimo`: el precio queda bajo el mínimo de Wompi del ambiente (sandbox: 150.000 COP)."""
    from core.billing.checkout import RecargaBajoElMinimo, RecargaNoDisponible, start_recarga
    from core.billing.plans import get_paquete_de_recarga

    if get_paquete_de_recarga(payload.paquete) is None:
        raise ApiError.bad_request("Paquete de recarga desconocido.", "unknown_package")

    try:
        checkout_url = await start_recarga(payload.paquete)
    except (RecargaNoDisponible, RecargaBajoElMinimo) as exc:
        raise ApiError(409, exc.code, str(exc)) from exc
    except Exception as exc:
        log.exception("plan_recarga_failed", paquete=payload.paquete)
        # El detalle (respuesta del proveedor, ids) va al log, no al cliente.
        raise ApiError(502, "checkout_failed", "No se pudo iniciar el pago. Intenta de nuevo en unos minutos.") from exc
    if checkout_url is None:
        raise ApiError.bad_request("La pasarela de pago no está configurada.", "checkout_unavailable")
    return SubscribeResponse(checkout_url=checkout_url)
