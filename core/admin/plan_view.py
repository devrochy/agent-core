"""Datos de plan/consumo para el panel (ADR-0045).

Aísla las consultas de billing de las vistas: `views.py` (página `/admin/plan` y
dashboard) y las plantillas consumen estas funciones. Todo es tolerante a fallos:
si falta el schema (migración no aplicada) o la suscripción, devuelve estructuras
vacías en vez de tumbar el panel.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from core.billing.enforcement import SubscriptionOverview
from core.billing.metrics import usage_snapshot
from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope

log = get_logger(__name__)


async def subscription_overview_or_none(tenant_id: uuid.UUID) -> SubscriptionOverview | None:
    from core.billing.enforcement import subscription_overview

    try:
        return await subscription_overview(tenant_id)
    except Exception as exc:  # schema ausente antes de migrar: no tumbar el panel
        log.warning("billing_overview_failed", tenant_id=str(tenant_id), error=type(exc).__name__)
        return None


async def billing_usage(
    tenant_id: uuid.UUID, overview: SubscriptionOverview | None
) -> list[dict[str, Any]]:
    """Consumo + límite por métrica (barras de progreso). [] si no hay plan."""
    if overview is None or not overview.limits:
        return []
    try:
        return await usage_snapshot(
            tenant_id, period_start=overview.period_start, limits=overview.limits
        )
    except Exception as exc:
        log.warning("billing_usage_failed", tenant_id=str(tenant_id), error=type(exc).__name__)
        return []


async def credito_del_mes(
    tenant_id: uuid.UUID, overview: SubscriptionOverview | None, *, now: datetime | None = None
) -> dict[str, Any] | None:
    """Crédito consumido en el mes del ciclo (HU-BILL-04/06, ADR-0144), o None si no se pudo
    medir (sin suscripción, schema sin migrar o fallo): el panel muestra «medición pendiente» en
    vez de una barra falsa. Ventana: `periodos.ventana_mensual` desde `period_start`."""
    from core.billing.creditos import (
        PLAYGROUND_GRATIS_POR_CICLO,
        creditos_enteros,
        leer_abonos,
        medir_creditos,
        repartir,
    )
    from core.billing.periodos import ventana_mensual
    from core.billing.plans import get_plan

    if overview is None or overview.period_start is None:
        return None
    inicio, fin = ventana_mensual(overview.period_start, overview.dia_ancla, now or datetime.now(UTC))
    plan = get_plan(overview.plan_id or "")
    try:
        async with tenant_scope(tenant_id):
            async with get_session() as session:
                consumo = await medir_creditos(session, tenant_id, desde=inicio, hasta=fin, por_agente=True)
                abonos = await leer_abonos(session, tenant_id, inicio)
    except Exception as exc:
        log.warning("billing_credit_failed", tenant_id=str(tenant_id), error=type(exc).__name__)
        return None
    # Mismo reparto que el turno (`creditos._saldo_del_mes`): mes → acumulado → bonificaciones → recargas
    # (ADR-0209 §2, ADR-0213 §2).
    reparto = repartir(consumo.total, (plan.monthly_credits if plan else None) or 0, abonos)
    return {
        "balance": {
            "total": float(reparto.total),
            "month": float(reparto.mes),
            "accumulated": float(reparto.acumulado),
            "accumulated_expires_at": reparto.acumulado_vence_en,
            "bonuses": float(reparto.bonificaciones),
            "top_ups": float(reparto.recargas),
            "used_month": float(reparto.usado_mes),
            "used_accumulated": float(reparto.usado_acumulado),
            "used_bonuses": float(reparto.usado_bonificaciones),
            "used_top_ups": float(reparto.usado_recargas),
            "over_balance": float(reparto.sobre_el_saldo),
        },
        "used": float(consumo.total),
        "used_rounded": creditos_enteros(consumo.total),
        "period_start": inicio,
        "period_end": fin,
        "by_concept": {k: float(v) for k, v in consumo.por_concepto.items()},
        "by_agent": [
            {"agent_id": a.agent_id, "name": a.name, "used": float(a.used)} for a in consumo.por_agente
        ],
        # Playground (ADR-0208 §15): consumo del ciclo, gratuito restante y lo que ya se cobra.
        "playground": {
            "used": float(consumo.playground_usado),
            "free_limit": float(PLAYGROUND_GRATIS_POR_CICLO),
            "free_remaining": float(consumo.playground_gratis_restante),
            "charged": float(consumo.por_concepto.get("playground", 0)),
        },
    }


async def billing_payments(tenant_id: uuid.UUID, limit: int = 20) -> list[dict[str, Any]]:
    """Historial de pagos de la plataforma, más recientes primero: los del plan y las recargas de créditos
    (`concepto`, con sus `creditos`; ADR-0209 §5), para que una recarga no se lea como pago del plan."""
    from core.billing.comprobacion import enlace_vigente
    from core.db.models import SubscriptionPayment

    ahora = datetime.now(UTC)
    try:
        async with tenant_scope(tenant_id):
            async with get_session() as session:
                rows = (
                    await session.execute(
                        select(SubscriptionPayment)
                        .where(
                            SubscriptionPayment.tenant_id == tenant_id,
                            SubscriptionPayment.deleted_at.is_(None),
                        )
                        .order_by(SubscriptionPayment.created_at.desc())
                        .limit(limit)
                    )
                ).scalars().all()
    except Exception as exc:
        log.warning("billing_payments_failed", tenant_id=str(tenant_id), error=type(exc).__name__)
        return []
    return [
        {
            "plan_id": p.plan_id,
            "amount_cop": float(p.amount_cop),
            "status": p.status,
            "provider": p.provider,
            "created_at": p.created_at,
            "paid_at": p.paid_at,
            # Solo un enlace que todavía sirve: uno caducado o de un cobro ya cerrado no se muestra.
            "checkout_url": p.checkout_url if enlace_vigente(p, ahora) else None,
            "periodo": p.periodo,
            "concepto": p.concepto or "plan",
            "creditos": float(p.creditos) if p.creditos is not None else None,
        }
        for p in rows
    ]


async def paquetes_de_recarga(tenant_id: uuid.UUID) -> list[dict[str, Any]]:
    """Paquetes de recarga con el precio del plan vigente (ADR-0209 §5), o [] si el negocio no puede
    comprar (sin suscripción activa o en Free) o no se pudo leer la suscripción."""
    from core.billing.checkout import recarga_disponible
    from core.billing.plans import PAQUETES_DE_RECARGA, descuento_de_recarga, precio_de_recarga
    from core.db.models import TenantSubscription

    try:
        async with tenant_scope(tenant_id):
            async with get_session() as session:
                sub = (
                    await session.execute(
                        select(TenantSubscription).where(
                            TenantSubscription.tenant_id == tenant_id, TenantSubscription.deleted_at.is_(None)
                        )
                    )
                ).scalar_one_or_none()
    except Exception as exc:  # no tumbar el panel
        log.warning("billing_recargas_failed", tenant_id=str(tenant_id), error=type(exc).__name__)
        return []
    plan = recarga_disponible(sub)
    if plan is None:
        return []
    descuento = descuento_de_recarga(plan) or 0
    paquetes: list[dict[str, Any]] = []
    for paquete in PAQUETES_DE_RECARGA:
        precio = precio_de_recarga(paquete, plan)
        if precio is None:
            continue
        paquetes.append(
            {
                "id": paquete.id,
                "creditos": paquete.creditos,
                "precio_lista_cop": paquete.precio_cop,
                "descuento_pct": descuento,
                "precio_cop": precio,
            }
        )
    return paquetes


async def cobro_del_periodo(tenant_id: uuid.UUID) -> tuple[dict[str, Any] | None, bool]:
    """El período que toca pagar del plan actual y si el plan se cambia por el asistente
    (HU-SH-04, ADR-0123). (None, …) para Free o sin suscripción: ahí se elige un plan."""
    from datetime import UTC, datetime, timedelta

    from core.billing.canales import vinculo_asistente
    from core.billing.periodos import periodo_a_cobrar, referencia_del_periodo
    from core.billing.plans import get_plan
    from core.config import get_settings
    from core.db.models import SubscriptionPayment, Tenant, TenantSubscription

    try:
        por_el_asistente = await vinculo_asistente(tenant_id) is not None
        now = datetime.now(UTC)
        async with tenant_scope(tenant_id):
            async with get_session() as session:
                sub = (
                    await session.execute(
                        select(TenantSubscription).where(
                            TenantSubscription.tenant_id == tenant_id, TenantSubscription.deleted_at.is_(None)
                        )
                    )
                ).scalar_one_or_none()
                plan = get_plan(sub.plan_id) if sub is not None else None
                tenant = await session.get(Tenant, tenant_id)
                if sub is None or plan is None or plan.is_free or tenant is None:
                    return None, por_el_asistente
                periodo = periodo_a_cobrar(
                    slug=tenant.slug,
                    plan_id=sub.plan_id,
                    status=sub.status,
                    period_end=sub.period_end,
                    dia_ancla=sub.dia_ancla,
                    now=now,
                )
                pagos = (
                    await session.execute(
                        select(SubscriptionPayment)
                        .where(
                            SubscriptionPayment.tenant_id == tenant_id,
                            SubscriptionPayment.status == "aprobado",
                            SubscriptionPayment.periodo.isnot(None),
                            SubscriptionPayment.deleted_at.is_(None),
                        )
                        .order_by(SubscriptionPayment.period_start.desc())
                        .limit(2)
                    )
                ).scalars().all()
    except Exception as exc:  # no tumbar el panel (mismo criterio que el resto de esta vista)
        log.warning("billing_cobro_failed", tenant_id=str(tenant_id), error=type(exc).__name__)
        return None, False

    def _canal(provider: str | None) -> str:
        return "asistente" if provider == "asistente" else "panel"

    ventana = timedelta(days=get_settings().billing_dias_renovacion)
    if not periodo.desde_cero and periodo.inicio > now + ventana:
        # Al día: se muestra el último período pagado; el siguiente todavía no se cobra
        # (pagar respondería «ya pagado», igual que `start_subscription`).
        ultimo = pagos[0] if pagos else None
        return (
            {
                "referencia": (ultimo.periodo if ultimo else None) or referencia_del_periodo(tenant.slug, sub.period_start),
                "inicio": ultimo.period_start if ultimo else sub.period_start,
                "fin": ultimo.period_end if ultimo else sub.period_end,
                "plan_id": ultimo.plan_id if ultimo else plan.id,
                "monto_cop": int(ultimo.amount_cop) if ultimo else plan.price_cop,
                "estado": "pagado",
                "pagado_por": _canal(ultimo.provider) if ultimo else None,
                "disponible_desde": periodo.inicio - ventana,
            },
            por_el_asistente,
        )
    pagado = next((p for p in pagos if p.periodo == periodo.referencia), None)
    return (
        {
            "referencia": periodo.referencia,
            "inicio": periodo.inicio,
            "fin": periodo.fin,
            "plan_id": plan.id,
            "monto_cop": plan.price_cop,
            "estado": "pagado" if pagado else "pendiente",
            "pagado_por": _canal(pagado.provider) if pagado else None,
            "disponible_desde": None,
        },
        por_el_asistente,
    )


async def dashboard_billing_summary(tenant_id: uuid.UUID) -> dict[str, Any]:
    """Resumen compacto para el dashboard: plan, días restantes, alerta de cuota."""
    overview = await subscription_overview_or_none(tenant_id)
    usage = await billing_usage(tenant_id, overview)
    # Rojo: SUPERÓ el límite (no basta con estar en el tope).
    alert = next((u for u in usage if u["exceeded"]), None)
    # Ámbar: dependiente de los usos RESTANTES -- avisa cuando queda poco margen
    # (<= 1 uso, o <= 20% del límite), nunca si ya no queda ninguno (0 = tope o
    # excedido). `remaining` se adjunta para que el banner sea accionable.
    warning = None
    for u in usage:
        if u["limit"] is None or u["exceeded"]:
            continue
        remaining = u["limit"] - u["used"]
        if remaining > 0 and (remaining <= 1 or remaining <= u["limit"] * 0.2):
            warning = {**u, "remaining": remaining}
            break
    return {
        "plan_name": overview.plan_name if overview else "—",
        "status": overview.status if overview else "sin_suscripcion",
        "operational": overview.operational if overview else True,
        "days_left": overview.days_left if overview else None,
        "alert_metric": alert,
        "warning_metric": warning,
        "has_plan": overview is not None and overview.plan_id is not None,
    }
