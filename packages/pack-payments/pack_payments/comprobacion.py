"""Comprobación activa de los links de pago pendientes del negocio (pasó en test el 2026-12-10).

El pago llega por el webhook de Wompi. Si el evento se pierde o llega a otra URL, la transacción se queda
`pendiente` para siempre aunque el cliente ya pagó (el link es de un solo uso: no se puede pagar otra vez). Esta
comprobación le pregunta a Wompi por las transacciones de cada link pendiente y aplica las aprobadas por la MISMA
puerta que el webhook (`_apply_webhook_event`): mismo cambio de estado, mismo evento de dominio (outbox, con
`dedupe_key`, así que un webhook tardío no duplica nada) y la misma comparación de monto.

Si Wompi no responde, no se concluye nada. Los rechazos no se aplican: el link de un solo uso permite reintentar.
Es el equivalente, para el pack de pagos del negocio, de `core.billing.comprobacion` (plataforma).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from core.db.session import get_session
from core.payments import ResultadoDePago
from core.shared.exceptions import PluginError
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_payments.models import PaymentTransaction
from pack_payments.providers.base import ConsultaIncompleta, PaymentRequestRejected, WebhookEvent

log = get_logger(__name__)

# El link de Wompi vence a las 24 h; con margen para un pago hecho al límite y un evento perdido.
VENTANA = timedelta(days=3)


async def comprobar_pendientes(*, ahora: datetime | None = None, referencia: str | None = None) -> dict[str, int]:
    """Aplica lo aprobado en Wompi para los links pendientes del negocio actual (`tenant_scope`).

    `referencia` limita la comprobación a una transacción (la referencia de negocio que dio quien pidió el link).
    Nunca lanza: devuelve `{pendientes, aplicados}`."""
    from pack_payments.module import _apply_webhook_event
    from pack_payments.proveedor import build_provider

    resumen = {"pendientes": 0, "aplicados": 0}
    ahora = ahora or datetime.now(UTC)
    tenant_id = get_current_tenant_id()
    try:
        async with get_session() as session:
            filtros = [
                PaymentTransaction.tenant_id == tenant_id,
                PaymentTransaction.status == "pendiente",
                PaymentTransaction.deleted_at.is_(None),
                PaymentTransaction.provider_reference.isnot(None),
                PaymentTransaction.created_at >= ahora - VENTANA,
            ]
            if referencia is not None:
                filtros.append(PaymentTransaction.reference == referencia)
            filas = (await session.execute(select(PaymentTransaction).where(*filtros))).scalars().all()
            pendientes = [
                (t.reference, str(t.provider_reference), t.cuenta_id, t.created_at) for t in filas
            ]
        resumen["pendientes"] = len(pendientes)
        por_cuenta: dict[uuid.UUID | None, list[tuple[str, str, datetime]]] = {}
        for reference, link, cuenta_id, creado in pendientes:
            por_cuenta.setdefault(cuenta_id, []).append((reference, link, creado))
        for cuenta_id, grupo in por_cuenta.items():
            resumen["aplicados"] += await _comprobar_cuenta(
                cuenta_id, grupo, ahora, _apply_webhook_event, build_provider
            )
    except Exception:
        log.exception("payments_comprobacion_fallo", tenant_id=str(tenant_id))
    return resumen


async def _comprobar_cuenta(cuenta_id, grupo, ahora, aplicar, construir) -> int:  # type: ignore[no-untyped-def]
    """Una cuenta Wompi del negocio (o la config del negocio si `cuenta_id` es None)."""
    from pack_payments.proveedor import tenant_config

    try:
        if cuenta_id is not None:
            from pack_payments.cuentas import config_de_cuenta

            config = await config_de_cuenta(cuenta_id)
        else:
            config = await tenant_config()
    except (PluginError, LookupError):
        log.warning("payments_comprobacion_sin_config", cuenta_id=str(cuenta_id or ""))
        return 0
    provider = construir(config)
    try:
        consulta = await provider.transacciones_de_links(
            {link for _, link, _ in grupo},
            desde=min(creado for *_, creado in grupo),
            hasta=ahora + timedelta(days=1),
        )
    except (PluginError, PaymentRequestRejected) as exc:
        log.warning("payments_comprobacion_sin_respuesta", error=str(exc)[:120])
        return 0
    if not consulta:
        return 0
    aplicados = 0
    for reference, link, _creado in grupo:
        aprobada = next((t for t in consulta.get(link, []) if t.status == "aprobado"), None)
        if aprobada is None:
            continue
        cents = aprobada.amount_in_cents
        evento = WebhookEvent(
            reference=reference,
            provider_reference=link,
            status="aprobado",
            raw={"origen": "comprobacion_activa", "transaction_id": aprobada.id},
            amount=cents / 100 if cents is not None else None,
        )
        raw = {"origen": "comprobacion_activa", "transaction_id": aprobada.id, "amount_in_cents": cents}
        transaccion = await aplicar(evento, raw, provider.provider_name, cuenta_id=cuenta_id)
        if transaccion is not None and transaccion.status == "aprobado":
            aplicados += 1
            log.info("payments_pago_recuperado", referencia=link)
    return aplicados


async def comprobar_referencias(referencias: list[str]) -> dict[str, ResultadoDePago]:
    """Qué pasó con cada cobro del negocio actual (adenda 2026-12-23 de ADR-0067), con una consulta por cuenta.

    A diferencia de `comprobar_pendientes` mira también las transacciones rechazadas (el link permite reintentar) y las
    reemplazadas (el cliente pudo pagar el link viejo). Lo que ya se sabe se responde sin preguntar. Lo aprobado se
    aplica por la puerta del webhook. `sin_pago` exige haber leído la lista completa.
    """
    tenant_id = get_current_tenant_id()
    async with get_session() as session:
        filas = (
            await session.execute(
                select(PaymentTransaction).where(
                    PaymentTransaction.tenant_id == tenant_id, PaymentTransaction.reference.in_(referencias)
                )
            )
        ).scalars().all()
    por_cobro: dict[str, list[ResultadoDePago]] = {r: [] for r in referencias}
    por_cuenta: dict[uuid.UUID | None, list[PaymentTransaction]] = {}
    for t in filas:
        if t.status in ("aprobado", "monto_distinto"):
            por_cobro[t.reference].append(_guardado(t))
        elif t.provider_reference:
            por_cuenta.setdefault(t.cuenta_id, []).append(t)
    for cuenta_id, grupo in por_cuenta.items():
        for reference, resultado in (await _preguntar(cuenta_id, grupo)).items():
            por_cobro[reference].extend(resultado)
    orden = ("aprobado", "monto_distinto", "desconocido", "en_proceso", "sin_pago")
    # Sin transacción nunca hubo link que pagar.
    return {
        r: min(vistos, key=lambda v: orden.index(v.estado)) if vistos else ResultadoDePago("sin_pago")
        for r, vistos in por_cobro.items()
    }


def _guardado(t: PaymentTransaction) -> ResultadoDePago:
    if t.status == "aprobado":  # solo se aprueba si el monto firmado coincide con el del link
        return ResultadoDePago("aprobado", float(t.amount), str(t.provider_reference or ""))
    return ResultadoDePago("monto_distinto", None, str(t.provider_reference or ""))


async def _preguntar(cuenta_id: uuid.UUID | None, grupo: list[PaymentTransaction]) -> dict[str, list[ResultadoDePago]]:
    from pack_payments.module import _apply_webhook_event
    from pack_payments.proveedor import build_provider, tenant_config

    salida: dict[str, list[ResultadoDePago]] = {t.reference: [] for t in grupo}
    completa = True
    try:
        if cuenta_id is not None:
            from pack_payments.cuentas import config_de_cuenta

            config = await config_de_cuenta(cuenta_id)
        else:
            config = await tenant_config()
        provider = build_provider(config)
        try:
            consulta = await provider.transacciones_de_links(
                {str(t.provider_reference) for t in grupo},
                # Un día de margen a cada lado: la API filtra por fecha y no por instante.
                desde=min(t.created_at for t in grupo) - timedelta(days=1),
                hasta=datetime.now(UTC) + timedelta(days=1),
            )
        except ConsultaIncompleta as exc:
            consulta, completa = exc.encontradas, False
            log.warning("payments_comprobacion_incompleta", cuenta_id=str(cuenta_id or ""), cobros=len(salida))
    except (PluginError, LookupError, PaymentRequestRejected) as exc:
        log.warning("payments_comprobacion_sin_respuesta", error=str(exc)[:120])
        consulta = None
    if consulta is None:
        return {r: [ResultadoDePago("desconocido")] for r in salida}
    for t in grupo:
        link = str(t.provider_reference)
        hechas = consulta.get(link, [])
        aprobada = next((h for h in hechas if h.status == "aprobado"), None)
        if aprobada is not None:
            cents = aprobada.amount_in_cents
            raw = {"origen": "comprobacion_activa", "transaction_id": aprobada.id, "amount_in_cents": cents}
            aplicada = await _apply_webhook_event(
                WebhookEvent(
                    reference=t.reference, provider_reference=link, status="aprobado", raw=raw,
                    amount=cents / 100 if cents is not None else None,
                ),
                raw, provider.provider_name, cuenta_id=cuenta_id,
            )
            salida[t.reference].append(_guardado(aplicada) if aplicada is not None else ResultadoDePago("desconocido"))
        elif any(h.status == "pendiente" for h in hechas):
            salida[t.reference].append(ResultadoDePago("en_proceso"))
        else:
            salida[t.reference].append(ResultadoDePago("sin_pago" if completa else "desconocido"))
    return salida
