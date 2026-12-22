"""Normalización del ciclo de vida de las suscripciones (ADR-0045).

El enforcement se calcula EN VIVO (no depende de este cron): el webhook y el
consumer bloquean un tenant con el trial/período vencido aunque este job no
corra. El cron solo mantiene el `status` de la suscripción al día para que el
panel muestre el estado correcto y para que las transiciones queden registradas.

- `trialing` con `trial_ends_at` vencido → `expired`.
- `active` con `period_end` vencido → `past_due`.
- HU-SH-04 (ADR-0123): cuando empieza un período que se pagó por adelantado, la suscripción
  pasa a ese período: `period_start` (la ventana de las cuotas) y su plan, si el pago traía
  otro (p. ej. un downgrade programado en el asistente).

La renovación (el cobro del período siguiente) es `core/billing/renovacion.py`, y la
conciliación de los dos canales, `core/billing/conciliacion.py`.

`cerrar_ciclos_de_credito` (HU-BILL-22, ADR-0209 §3) es otro cron, cada hora: cierra el ciclo de
créditos que acaba de terminar y arrastra recargas y acumulado al siguiente (`core/billing/cierre_de_ciclo.py`).

No suspende el tenant ni borra nada: eso es billing (operacional), no el ciclo
de vida `active|suspended` de `docs/MULTITENANT.md`.

Enmienda 2026-12-22 de ADR-0045:
- un negocio de `BILLING_NEGOCIOS_EXENTOS` (el de la casa) no pasa a `expired`/`past_due`;
- cuando un negocio con conexiones activas pasa a `expired`/`past_due` (desde ese momento sus
  clientes no reciben respuesta), alerta al master: `send_alert` crítica y push a los dueños de los
  negocios vendedores (como la conciliación). Sin conexiones activas no hay a quién dejar sin
  respuesta y no se alerta.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from core.db.models import ChannelConnection, SubscriptionPayment, Tenant, TenantSubscription
from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope

log = get_logger(__name__)


async def normalize_expired_subscriptions() -> dict[str, int]:
    """Transiciona a `expired`/`past_due` toda suscripción vencida y pasa al período que
    empezó hoy si estaba pagado por adelantado.

    Enumera los tenants vivos (tabla de sistema, sin RLS) y entra a cada uno con
    su propio `tenant_scope`, porque `tenant_subscriptions` sí tiene RLS.
    """
    from sqlalchemy import select

    from core.billing.exentos import es_exento

    now = datetime.now(UTC)
    counts = {"expired": 0, "past_due": 0, "periodo_nuevo": 0}
    bloqueados: list[NegocioBloqueado] = []

    async with get_session() as session:
        tenants = (
            await session.execute(
                select(Tenant.id, Tenant.slug).where(Tenant.deleted_at.is_(None))
            )
        ).all()

    for tenant_id, slug in tenants:
        exento = es_exento(tenant_id)
        async with tenant_scope(tenant_id):
            async with get_session() as session:
                sub = (
                    await session.execute(
                        select(TenantSubscription).where(
                            TenantSubscription.tenant_id == tenant_id,
                            TenantSubscription.deleted_at.is_(None),
                        )
                    )
                ).scalar_one_or_none()
                if sub is None:
                    continue
                if sub.status == "trialing":
                    deadline = sub.trial_ends_at or sub.period_end
                    if deadline is not None and deadline < now and not exento:
                        sub.status = "expired"
                        counts["expired"] += 1
                        await _anotar_si_tiene_conexiones(session, bloqueados, tenant_id, slug, sub)
                elif sub.status == "active":
                    if sub.period_end is not None and sub.period_end < now:
                        if not exento:
                            sub.status = "past_due"
                            counts["past_due"] += 1
                            await _anotar_si_tiene_conexiones(session, bloqueados, tenant_id, slug, sub)
                    else:
                        vigente = (
                            await session.execute(
                                select(SubscriptionPayment)
                                .where(
                                    SubscriptionPayment.tenant_id == tenant_id,
                                    SubscriptionPayment.status == "aprobado",
                                    SubscriptionPayment.periodo.isnot(None),
                                    SubscriptionPayment.period_start <= now,
                                    SubscriptionPayment.period_end > now,
                                    SubscriptionPayment.deleted_at.is_(None),
                                )
                                .order_by(SubscriptionPayment.period_start.desc())
                                .limit(1)
                            )
                        ).scalar_one_or_none()
                        if vigente is not None and vigente.period_start is not None and (
                            sub.period_start is None or vigente.period_start > sub.period_start
                        ):
                            sub.period_start = vigente.period_start
                            sub.plan_id = vigente.plan_id
                            counts["periodo_nuevo"] += 1

    if any(counts.values()):
        log.info("subscriptions_normalized", **counts)
    for bloqueado in bloqueados:
        await _alertar_bloqueo(bloqueado)
    return counts


@dataclass(frozen=True)
class NegocioBloqueado:
    tenant_id: uuid.UUID
    slug: str
    estado: str
    plan_id: str
    conexiones: int


async def _anotar_si_tiene_conexiones(
    session, bloqueados: list[NegocioBloqueado], tenant_id: uuid.UUID, slug: str, sub: TenantSubscription
) -> None:
    """Anota el negocio que acaba de quedar bloqueado si tiene conexiones activas (dentro de su
    `tenant_scope`: `channel_connections` tiene RLS). La alerta sale después, fuera de la transacción."""
    from sqlalchemy import func, select

    from core.gateway.conexion_pruebas import CANAL as CANAL_DE_PRUEBAS

    conexiones = (
        await session.execute(
            select(func.count())
            .select_from(ChannelConnection)
            .where(
                ChannelConnection.tenant_id == tenant_id,
                ChannelConnection.active.is_(True),
                ChannelConnection.deleted_at.is_(None),
                ChannelConnection.channel != CANAL_DE_PRUEBAS,  # el Centro de pruebas no tiene clientes
            )
        )
    ).scalar_one()
    if conexiones:
        bloqueados.append(NegocioBloqueado(tenant_id, slug, sub.status, sub.plan_id, int(conexiones)))


async def _alertar_bloqueo(bloqueado: NegocioBloqueado) -> None:
    """Alerta crítica y push a los dueños de los vendedores. Best-effort: nunca rompe el cron. Solo
    slug, plan, estado y cuántas conexiones: nada de los clientes del negocio."""
    titulo = f"El negocio {bloqueado.slug} dejó de responder: su plan quedó en {bloqueado.estado}"
    detalle = (
        f"Negocio {bloqueado.slug} ({bloqueado.tenant_id}), plan {bloqueado.plan_id}: la suscripción pasó a "
        f"{bloqueado.estado} y tiene {bloqueado.conexiones} conexión(es) activa(s). Desde ahora sus clientes no "
        "reciben respuesta (tenant_operativo). Salida: que pague el período desde /plan, o extenderlo en el panel "
        "de la plataforma (POST /admin/platform/tenants/{id}/plan)."
    )
    try:
        from core.shared.alerts import send_alert

        await send_alert(titulo, detalle, severity="critical")
    except Exception:
        log.exception("billing_alerta_bloqueo_fallo", tenant_id=str(bloqueado.tenant_id))
    try:
        from core.provisioning.vendedores import vendedores_configurados
        from core.tasks.push_tasks import notify_owners_push

        for vendedor in vendedores_configurados():
            notify_owners_push.delay(
                str(vendedor),
                "Un negocio dejó de responder",
                f"{bloqueado.slug}: su plan quedó en {bloqueado.estado} con {bloqueado.conexiones} conexión(es) activa(s).",
                {"kind": "negocio_bloqueado_por_plan", "negocio_bloqueado_id": str(bloqueado.tenant_id)},
            )
    except Exception:
        log.warning("billing_alerta_bloqueo_push_fallido", tenant_id=str(bloqueado.tenant_id), exc_info=True)


# Tras cuánto del ciclo nuevo se deja de intentar cerrar el anterior. El cron corre cada hora y el cierre es
# idempotente: la gracia solo acota cuántas veces se mide el ciclo cerrado (no cada hora del mes) y cubre un
# beat caído varios días.
GRACIA_DEL_CIERRE = timedelta(days=7)


async def cerrar_ciclos_de_credito(now: datetime | None = None) -> dict[str, int]:
    """Cierra el ciclo de créditos anterior de cada negocio con suscripción (ADR-0209 §3).

    Para cada negocio (cada uno en su propio `tenant_scope` y su propia transacción, sin cruzar datos):
    la ventana actual de `ventana_mensual` y, si no es la primera del período y empezó hace menos de
    `GRACIA_DEL_CIERRE`, cierra la anterior con `cerrar_ciclo`. Corre también para negocios vencidos o
    cancelados (`tenant_operativo` los tendría sin operar): así las recargas no se pierden y lo acumulado
    sigue venciendo. Un negocio que falla se registra y no frena a los demás.

    Entre el inicio del ciclo y la pasada siguiente (hasta una hora) los abonos arrastrados aún no
    cuentan: el ciclo nuevo empieza con el crédito del mes completo, así que no corta a nadie."""
    from sqlalchemy import select

    from core.billing.cierre_de_ciclo import cerrar_ciclo, meses_que_acumula
    from core.billing.periodos import ventana_mensual
    from core.billing.plans import get_plan

    now = now or datetime.now(UTC)
    counts = {"cerrados": 0, "abonos": 0, "fallidos": 0}

    async with get_session() as session:
        tenant_ids = (
            await session.execute(select(Tenant.id).where(Tenant.deleted_at.is_(None)))
        ).scalars().all()

    for tenant_id in tenant_ids:
        try:
            async with tenant_scope(tenant_id):
                async with get_session() as session:
                    sub = (
                        await session.execute(
                            select(TenantSubscription).where(
                                TenantSubscription.tenant_id == tenant_id,
                                TenantSubscription.deleted_at.is_(None),
                            )
                        )
                    ).scalar_one_or_none()
                    if sub is None or sub.period_start is None:
                        continue
                    inicio, fin = ventana_mensual(sub.period_start, sub.dia_ancla, now)
                    if inicio <= sub.period_start or now - inicio > GRACIA_DEL_CIERRE:
                        continue
                    previo_inicio, previo_fin = ventana_mensual(
                        sub.period_start, sub.dia_ancla, inicio - timedelta(microseconds=1)
                    )
                    plan = get_plan(sub.plan_id)
                    cierre = await cerrar_ciclo(
                        session,
                        tenant_id,
                        credito_mensual=plan.monthly_credits if plan else None,
                        acumulable_meses=meses_que_acumula(sub.plan_id, sub.status),
                        inicio=previo_inicio,
                        hasta=previo_fin,
                        siguiente_inicio=inicio,
                        siguiente_fin=fin,
                        dia_ancla=sub.dia_ancla,
                    )
                    if cierre.insertados:
                        counts["cerrados"] += 1
                        counts["abonos"] += cierre.insertados
        except Exception as exc:  # un negocio no frena el cierre de los demás
            counts["fallidos"] += 1
            log.error("billing_cierre_de_ciclo_fallo", tenant_id=str(tenant_id), error=type(exc).__name__)

    if any(counts.values()):
        log.info("billing_ciclos_cerrados", **counts)
    return counts
