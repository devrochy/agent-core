"""Comprobación activa de los cobros pendientes de la plataforma (ADR-0046, enmienda de este PR).

El pago de un plan o de una recarga llega por el webhook de Wompi. Si el evento se pierde o llega a otra
ruta (pasó en test el 2026-12-02: el pago estaba aprobado y el negocio seguía vencido), el cobro se queda
`pendiente` para siempre. Esta comprobación le pregunta a Wompi, por cada link pendiente del negocio:

1. **aprobado** con el monto del cobro → se aplica por la misma puerta que el webhook (`apply_payment`,
   idempotente, con el id de la transacción: no se puede aplicar dos veces);
2. **sin transacción aprobada y con el link caducado** (los links de Wompi vencen a las 24 h) → el intento
   pasa a `anulado`, así no queda un enlace roto a la vista y `start_subscription` crea uno nuevo.

Si Wompi no responde, no se concluye nada: ni se aplica ni se anula. Se llama desde `/plan` (con freno por
negocio), desde `start_subscription` y desde el cron `core.billing_comprobacion`.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from core.billing.providers import get_billing_provider
from core.billing.providers.base import BillingProviderError
from core.db.models import SubscriptionPayment, Tenant, utcnow
from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope

log = get_logger(__name__)

# El link de Wompi vence a las 24 h de crearse; una hora más de margen antes de darlo por caducado.
VIDA_DEL_LINK = timedelta(hours=25)
# Freno por negocio para la comprobación que dispara abrir `/plan`: no es una consulta a Wompi por visita.
_FRENO_S = 60.0
_ultima: dict[uuid.UUID, float] = {}


def enlace_vigente(pago: SubscriptionPayment, now: datetime | None = None) -> bool:
    """Si el enlace guardado de un cobro todavía sirve para pagar (pendiente y dentro de su vida)."""
    now = now or datetime.now(UTC)
    return bool(pago.status == "pendiente" and pago.checkout_url and pago.updated_at > now - VIDA_DEL_LINK)


async def comprobar_cobros_pendientes(
    tenant_id: uuid.UUID, *, now: datetime | None = None, con_freno: bool = False, proveedor: Any = None
) -> dict[str, int]:
    """Aplica lo aprobado en Wompi y anula lo caducado. Nunca lanza: devuelve el conteo de la corrida."""
    from core.billing.checkout import TransaccionYaAplicada, apply_payment

    resumen = {"pendientes": 0, "aplicados": 0, "anulados": 0}
    now = now or datetime.now(UTC)
    if con_freno:
        antes = _ultima.get(tenant_id)
        if antes is not None and time.monotonic() - antes < _FRENO_S:
            return resumen
        _ultima[tenant_id] = time.monotonic()
    provider = proveedor or get_billing_provider()
    if provider is None:
        return resumen
    try:
        async with tenant_scope(tenant_id):
            async with get_session() as session:
                filas = (
                    await session.execute(
                        select(SubscriptionPayment).where(
                            SubscriptionPayment.tenant_id == tenant_id,
                            SubscriptionPayment.status == "pendiente",
                            SubscriptionPayment.provider == provider.provider_name,
                            SubscriptionPayment.provider_reference.isnot(None),
                            SubscriptionPayment.checkout_url.isnot(None),
                            SubscriptionPayment.deleted_at.is_(None),
                        )
                    )
                ).scalars().all()
                pendientes = [
                    (p.id, p.provider_reference, p.amount_cop, p.created_at, p.updated_at) for p in filas
                ]
        resumen["pendientes"] = len(pendientes)
        if not pendientes:
            return resumen
        links = {ref for _, ref, *_ in pendientes}
        desde = min(creado for *_, creado, _ in pendientes)
        consulta = await provider.transacciones_de_links(links, desde=desde, hasta=now + timedelta(days=1))
        if consulta is None:
            return resumen
        anular: list[uuid.UUID] = []
        for pago_id, ref, monto, _creado, actualizado in pendientes:
            esperado = round(float(monto) * 100)
            aprobada = next(
                (t for t in consulta.get(ref, []) if t.status == "aprobado" and t.amount_in_cents == esperado),
                None,
            )
            if aprobada is not None:
                try:
                    if await apply_payment(
                        provider_reference=ref,
                        status="aprobado",
                        amount_in_cents=aprobada.amount_in_cents,
                        tenant_id=tenant_id,
                        transaction_id=aprobada.id,
                    ):
                        resumen["aplicados"] += 1
                        log.info("billing_pago_recuperado", tenant_id=str(tenant_id), referencia=ref)
                except TransaccionYaAplicada:
                    log.warning("billing_pago_recuperado_ya_aplicado", tenant_id=str(tenant_id), referencia=ref)
            elif actualizado <= now - VIDA_DEL_LINK and not any(
                t.status == "pendiente" for t in consulta.get(ref, [])
            ):
                anular.append(pago_id)
        if anular:
            async with tenant_scope(tenant_id):
                async with get_session() as session:
                    for pago_id in anular:
                        pago = await session.get(SubscriptionPayment, pago_id)
                        if pago is not None and pago.status == "pendiente":
                            pago.status = "anulado"
                            pago.updated_at = utcnow()
                            resumen["anulados"] += 1
                    await session.commit()
            log.info("billing_enlaces_caducados_anulados", tenant_id=str(tenant_id), cantidad=len(anular))
    except BillingProviderError as exc:
        log.warning("billing_comprobacion_sin_respuesta", tenant_id=str(tenant_id), error=str(exc)[:120])
    except Exception:
        log.exception("billing_comprobacion_fallo", tenant_id=str(tenant_id))
    return resumen


async def comprobar_todos(now: datetime | None = None) -> dict[str, int]:
    """Cron: la comprobación de cada negocio activo. Un negocio que falla no frena a los demás."""
    now = now or datetime.now(UTC)
    async with get_session() as session:
        tenant_ids = (
            await session.execute(select(Tenant.id).where(Tenant.deleted_at.is_(None), Tenant.status == "active"))
        ).scalars().all()
    totales = {"negocios": len(tenant_ids), "pendientes": 0, "aplicados": 0, "anulados": 0}
    for tenant_id in tenant_ids:
        r = await comprobar_cobros_pendientes(tenant_id, now=now)
        for k in ("pendientes", "aplicados", "anulados"):
            totales[k] += r[k]
    if totales["aplicados"] or totales["anulados"]:
        log.info("billing_comprobacion", **totales)
    return totales
