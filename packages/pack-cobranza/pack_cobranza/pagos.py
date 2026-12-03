"""Cobro digital del pack-cobranza (ADR-0067).

- Genera el link/QR de una cuota **usando la capacidad del core** que aporta
  `pack_payments` (sin importar ese pack); si no está, cae a una **cuenta
  informativa** configurable en `CobranzaConfig`.
- Se **suscribe** a `ON_PAYMENT_CONFIRMED`: al confirmarse el pago, registra el
  `Pago` de la cuota (idempotente), marca la cuota pagada y mueve caja/saldo.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select

from core.db.session import get_owned, get_session
from core.payments import PaymentCapabilityError, qr_png_data_uri
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id, tenant_scope
from pack_cobranza.config import CobranzaConfig
from pack_cobranza.models import AuditoriaCartera, Caja, Cuota, LinkPago, Pago, Prestamo

log = get_logger(__name__)

PLUGIN_ID = "pack_cobranza"


async def capability_del_tenant():
    """Capacidad de pagos del negocio (hay pasarela y un tipo de pago en línea activo, ADR-0220), o `None`."""
    from core.payments import capacidad_de_pagos
    from core.plugin_manager import plugin_manager

    if not plugin_manager.is_active(PLUGIN_ID):
        return None
    return await capacidad_de_pagos()


async def config_del_tenant() -> CobranzaConfig | None:
    from core.plugin_manager import plugin_manager

    config = await plugin_manager.load_config(PLUGIN_ID)
    return config if isinstance(config, CobranzaConfig) else None


async def cuenta_informativa() -> dict[str, Any] | None:
    """La cuenta de transferencia con la que cobra cobranza sin pasarela: el primer tipo de transferencia activo del
    negocio (ADR-0220, la cuenta informativa se absorbió como tipo). `None` si no hay: se usa la config vieja."""
    from core.payments import tipos_servicio
    from core.payments.tipos import cuenta_de

    activos = [t for t in await tipos_servicio.listar() if t.enabled and t.kind == "transferencia"]
    return cuenta_de(activos[0]) if activos else None


def datos_informativos(cfg: CobranzaConfig, monto: float, cuenta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Cuenta informativa (sin pasarela): datos + QR del alias o de la imagen. Con `cuenta` (el tipo de transferencia
    del negocio) manda sobre los `pago_*` de la config, que quedan de respaldo hasta retirarlos (HU-PAG-05)."""
    alias = (cfg.pago_alias or "").strip()
    if cuenta is None:
        titular, banco, tipo, numero = cfg.pago_titular, cfg.pago_banco, cfg.pago_tipo_cuenta, cfg.pago_numero_cuenta
    elif cuenta.get("entity") == "Llave":  # una llave de billetera (Nequi, Daviplata) no es una cuenta bancaria
        titular, banco, tipo, numero = cuenta.get("holderName", ""), "", "", ""
        alias = alias or str(cuenta.get("accountNumber") or "")
    else:
        titular, banco = cuenta.get("holderName", ""), cuenta.get("entity", "")
        tipo, numero = cuenta.get("accountType", ""), cuenta.get("accountNumber", "")
    qr = (cfg.pago_qr_imagen_url or "").strip() or qr_png_data_uri(alias)
    return {
        "modo": "informativo",
        "monto": monto,
        "titular": titular,
        "banco": banco,
        "tipoCuenta": tipo,
        "numeroCuenta": numero,
        "alias": alias,
        "qrPng": qr,
        "nota": "Transfiere y registra el pago al confirmarlo.",
    }


async def _caja(session, tenant_id: uuid.UUID, cartera_id: uuid.UUID) -> Caja:
    caja = (await session.execute(select(Caja).where(Caja.tenant_id == tenant_id, Caja.cartera_id == cartera_id))).scalar_one_or_none()
    if caja is None:
        caja = Caja(tenant_id=tenant_id, cartera_id=cartera_id, saldo_inicial=Decimal(0), saldo_actual=Decimal(0))
        session.add(caja)
        await session.flush()
    return caja


async def _on_payment_confirmed(reference: str | None = None, amount: Any = None, **_: Any) -> None:
    """Registra el pago de la cuota cuando la pasarela confirma (idempotente)."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None or not reference:
        return
    from core.agents.instalaciones_agente import packs_del_negocio

    async with tenant_scope(tenant_id):
        # Guard de enablement: este handler está suscrito de forma global (event
        # bus), pero SOLO debe procesar pagos de tenants con cobranza activa.
        if "pack_cobranza" not in await packs_del_negocio(tenant_id):
            return
        async with get_session() as session:
            link = (await session.execute(select(LinkPago).where(LinkPago.tenant_id == tenant_id, LinkPago.referencia == reference))).scalar_one_or_none()
            if link is None or link.cuota_id is None or link.estado == "usado":
                return
            cuota = await get_owned(session, Cuota, link.cuota_id)
            if cuota is None:
                return
            # La cuota puede ser de un préstamo O de una suscripción (sin préstamo,
            # ADR-0082): el pago se cuelga del préstamo solo si existe (HU-SUB-02).
            prestamo = (
                await get_owned(session, Prestamo, cuota.prestamo_id)
                if cuota.prestamo_id is not None
                else None
            )
            valor = Decimal(str(amount)) if amount is not None else Decimal(link.monto or 0)

            # Pago previo de la cuota (abonos anteriores) -- para saber si este
            # pago la deja saldada o es parcial (HU-SUB-02).
            pagado_antes = Decimal(
                (
                    await session.execute(
                        select(func.coalesce(func.sum(Pago.valor), 0)).where(
                            Pago.tenant_id == tenant_id,
                            Pago.cuota_id == cuota.id,
                            Pago.deleted_at.is_(None),
                        )
                    )
                ).scalar_one()
                or 0
            )
            esperado = Decimal(cuota.valor_esperado or 0)
            cliente_id = link.cliente_id or (prestamo.cliente_id if prestamo else None)
            if cliente_id is None:
                # Sin cliente resoluble no se puede registrar el pago (NOT NULL).
                log.warning("cobranza_pago_sin_cliente", reference=reference, cuota_id=str(cuota.id))
                return

            session.add(
                Pago(
                    tenant_id=tenant_id,
                    cliente_id=cliente_id,
                    prestamo_id=cuota.prestamo_id,
                    cuota_id=cuota.id,
                    valor=valor,
                    metodo_pago="en_linea",
                    registrado_por="pasarela",
                    idempotency_key=f"link-{reference}",
                )
            )
            # Saldada solo si el acumulado cubre el valor esperado; si no, sigue
            # pendiente y queda como abono.
            saldada = (pagado_antes + valor) >= esperado
            if saldada:
                cuota.estatus = "pagada"
            cartera_id = prestamo.cartera_id if prestamo else None
            if prestamo is not None:
                prestamo.saldo = prestamo.saldo - valor
            if cartera_id is not None:
                caja = await _caja(session, tenant_id, cartera_id)
                caja.saldo_actual = caja.saldo_actual + valor
            link.estado = "usado"
            await session.flush()
            session.add(
                AuditoriaCartera(
                    tenant_id=tenant_id, entidad="pago", entidad_id=cuota.id, operacion="crear",
                    valores_despues={
                        "valor": float(valor), "metodo": "en_linea", "referencia": reference,
                        "saldada": saldada, "pagado_antes": float(pagado_antes), "esperado": float(esperado),
                    },
                    actor_rol="pasarela", motivo="Pago en línea confirmado",
                )
            )
    log.info("cobranza_pago_en_linea", reference=reference)


async def crear_link_para_cuota(
    cuota: Cuota, cfg: CobranzaConfig, *, cliente_id: uuid.UUID | None = None
) -> dict[str, Any]:
    """Crea (o reutiliza) el link/QR de una cuota. Devuelve el payload para la app."""
    tid = get_current_tenant_id()
    async with get_session() as session:
        pagado = Decimal((await session.execute(select(func.coalesce(func.sum(Pago.valor), 0)).where(Pago.tenant_id == tid, Pago.cuota_id == cuota.id, Pago.deleted_at.is_(None)))).scalar_one() or 0)
    saldo = max(Decimal(cuota.valor_esperado) - pagado, Decimal(0))
    monto = float(saldo)
    cap = await capability_del_tenant()
    if cap is None:
        return datos_informativos(cfg, monto, await cuenta_informativa())

    reference = f"cob-{cuota.id}"
    try:
        link = await cap.create_link(reference=reference, amount=monto, description=f"Cuota {cuota.numero_cuota}")
    except PaymentCapabilityError:
        # Rechazo de NEGOCIO (p. ej. monto bajo el mínimo): resultado controlado,
        # el pack SIGUE habilitado (HU-ARCH-18). Se cae a la cuenta informativa.
        log.warning("cobranza_link_rechazado", cuota_id=str(cuota.id), monto=monto)
        return {
            "modo": "monto_bajo_minimo",
            "monto": monto,
            "mensaje": "El pago en línea no está disponible para este monto; usá otro medio.",
        }
    async with get_session() as session:
        existente = (await session.execute(select(LinkPago).where(LinkPago.tenant_id == tid, LinkPago.referencia == link.reference))).scalar_one_or_none()
        if existente is None:
            session.add(LinkPago(tenant_id=tid, cuota_id=cuota.id, prestamo_id=cuota.prestamo_id, cliente_id=cliente_id, referencia=link.reference, url=link.url or "", monto=saldo))
        elif link.url:
            existente.url = link.url
            if cliente_id is not None and existente.cliente_id is None:
                existente.cliente_id = cliente_id
    return {
        "modo": "online",
        "monto": monto,
        "referencia": link.reference,
        "url": link.url,
        "qrPng": qr_png_data_uri(link.qr_payload or link.url or ""),
        "metodos": [m.id for m in cap.methods()],
    }


__all__ = ["PaymentCapabilityError", "capability_del_tenant", "config_del_tenant", "crear_link_para_cuota", "datos_informativos"]
