"""Handler de `order.paid` y `order.delivered` (ADR-0221 §3, §5 y §13, HU-FAC-03).

Comprueba lo mínimo y casi siempre inserta. NO consulta `is_disabled_for_tenant` (esa marca la escribe una tool que falla
en un turno y con ella se perderían facturas legales sin rastro) ni `packs_del_negocio` (el negocio factura aunque ningún
agente tenga el pack). Sin red, sin PDF y sin configuración del proveedor: solo lecturas locales y un
`INSERT … ON CONFLICT DO NOTHING` sobre `UNIQUE (tenant_id, order_id)`.

Un fallo aquí nunca frena el pedido: se registra con un código estable y no se relanza (el evento no se reintenta por
culpa de facturación).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from core.db.models import Customer
from core.db.session import get_session
from core.shared.facturacion_simulada import simulado_permitido
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_invoicing import avisos, calculo, datos_cliente, destino
from pack_invoicing import emisor as emisor_
from pack_invoicing.documento import COMPROBANTE_INTERNO, FACTURA_ELECTRONICA, SIMULADO
from pack_invoicing.estados import (
    ESPERANDO_DATOS,
    MONTO_NO_CUADRA,
    PENDIENTE_APROBACION,
    REQUIERE_REVISION,
    SNAPSHOT_DESCONOCIDO,
)
from pack_invoicing.models import Factura, utcnow

log = get_logger(__name__)

CONTRA_ENTREGA = "efectivo_contraentrega"
CANAL_DE_PRUEBA = "test"
CANAL_MOSTRADOR = "mostrador"
CANAL_TIENDA = "tienda"
# Mismo valor que `pack_commerce.admin_api.CLIENTE_MOSTRADOR_EXTERNAL_ID` (un pack no importa de otro).
CLIENTE_MOSTRADOR_EXTERNAL_ID = "mostrador:sin-datos"
PROVEEDOR_SIMULADO = "simulado"


def _tipo_de_documento(canal: str | None, vista: emisor_.AjustesVista) -> str | None:
    """`simulado` en el canal de prueba (y solo si el ambiente lo permite: si no, `None` = no se crea nada)."""
    if canal == CANAL_DE_PRUEBA:
        return SIMULADO if simulado_permitido() else None
    if vista.provider == PROVEEDOR_SIMULADO:
        # Un negocio que eligió el proveedor simulado emite documentos de prueba, nunca facturas.
        return SIMULADO if simulado_permitido() else None
    return FACTURA_ELECTRONICA if vista.document_kind == FACTURA_ELECTRONICA else COMPROBANTE_INTERNO


async def _crear(payload: dict[str, Any], *, evento: str) -> tuple[Any, str | None]:
    """Inserta la factura. Devuelve `(id, estado)` si la creó, o `(None, None)` si no hizo nada."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        return None, None
    ids = calculo.ids_del_payload(payload)
    if ids is None:  # sin `order_id` o `customer_id` no hay fila posible (`NOT NULL`)
        log.warning("invoicing_evento_sin_ids", evento=evento)
        return None, None
    order_id, customer_id = ids
    metodo = str(payload.get("payment_method") or "").strip().lower()[:40]
    # `order.paid` de un contra entrega no factura (nadie ha entregado) y `order.delivered` de otro método ya lo cubrió
    # `order.paid`: cada método tiene un solo disparador.
    if (evento == "order.delivered") != (metodo == CONTRA_ENTREGA):
        return None, None
    canal = str(payload.get("channel") or "")[:40] or None

    vista = await emisor_.obtener()
    if not vista.enabled:
        log.info("invoicing_evento_ignorado_apagada", evento=evento)  # sin esto un pedido sin factura no deja rastro
        return None, None
    tipo = _tipo_de_documento(canal, vista)
    if tipo is None:
        return None, None

    estado_foto: str | None = None
    foto: calculo.Foto | None = None
    try:
        foto = calculo.leer_foto(payload)
        if not foto.cuadra:
            estado_foto = MONTO_NO_CUADRA
    except calculo.FotoIlegible as exc:
        estado_foto = SNAPSHOT_DESCONOCIDO if str(exc) == "snapshot" else MONTO_NO_CUADRA

    async with get_session() as session:
        cliente = (
            await session.execute(
                select(Customer).where(
                    Customer.id == (calculo.cliente_fiscal(payload) or customer_id), Customer.tenant_id == tenant_id
                )
            )
        ).scalar_one_or_none()
        datos = (
            datos_cliente.desde_perfil(cliente.attributes, nombre_cliente=cliente.name, telefono=cliente.contact_phone)
            if cliente is not None
            else {}
        )
        ahora = utcnow()
        datos_hasta = None
        # ADR-0231 §4: la venta de mostrador al cliente genérico («sin datos») sale a consumidor final de
        # inmediato si el negocio lo permite; con el cliente enfrente no se esperan las 72 h.
        # En la tienda pasa igual: el comprador ya se fue y no hay chat por donde pedirle nada (ADR-0235 §11).
        sin_quien_responda = canal == CANAL_TIENDA and vista.allow_final_consumer and bool(datos_cliente.faltantes(datos, tipo))
        mostrador_sin_datos = (
            canal == CANAL_MOSTRADOR
            and cliente is not None
            and cliente.channel == "manual"
            and cliente.external_id == CLIENTE_MOSTRADOR_EXTERNAL_ID
            and vista.allow_final_consumer
        )
        if estado_foto is not None:
            estado, motivo = REQUIERE_REVISION, estado_foto
        elif mostrador_sin_datos or sin_quien_responda:
            datos = dict(datos_cliente.CONSUMIDOR_FINAL)
            estado, motivo = destino.estado_al_completar(vista.mode, metodo), None
        elif datos_cliente.faltantes(datos, tipo):
            # Con `permitir_consumidor_final` también se piden los datos primero (ADR-0221 §9).
            estado, motivo = ESPERANDO_DATOS, None
            datos_hasta = ahora + timedelta(hours=vista.data_deadline_hours)
        else:
            estado, motivo = destino.estado_al_completar(vista.mode, metodo), None
        impuesto, tarifa = (
            calculo.impuesto(foto.total, responsable_de_iva=vista.vat_responsible, tarifa=vista.vat_rate)
            if foto is not None
            else (Decimal("0.00"), None)
        )
        valores: dict[str, Any] = {
            "tenant_id": tenant_id,
            "order_id": order_id,
            "customer_id": customer_id,
            "conversation_id": foto.conversation_id if foto else None,
            "channel": canal,
            "order_number": foto.public_order_number if foto else None,
            "payment_method": metodo or "desconocido",
            "document_type": tipo,
            "currency": foto.currency if foto else "COP",
            "lines": [
                {"description": r.description, "quantity": r.quantity, "unit_price": str(r.unit_price), "line_total": str(r.line_total)}
                for r in (foto.renglones if foto else ())
            ],
            "subtotal": foto.subtotal if foto else 0,
            "discount": foto.discount if foto else 0,
            "total": foto.total if foto else 0,
            "tax": impuesto,
            "vat_rate": tarifa,
            "customer_data": datos,
            "status": estado,
            "pending_reason": motivo,
            "datos_hasta": datos_hasta,
            "next_attempt_at": ahora if estado == "emitiendo" else None,
        }
        # `ON CONFLICT DO NOTHING` sobre (tenant, pedido): un evento repetido, o `order.paid` y luego `order.delivered`,
        # dejan una sola factura.
        nuevo = (
            await session.execute(
                insert(Factura)
                .values(**valores)
                .on_conflict_do_nothing(index_elements=["tenant_id", "order_id"])
                .returning(Factura.id)
            )
        ).scalar_one_or_none()
    if nuevo is None:
        return None, None
    return (nuevo, order_id), estado


async def _procesar(payload: dict[str, Any], *, evento: str) -> None:
    try:
        creada, estado = await _crear(payload, evento=evento)
    except Exception as exc:
        # Un negocio sin el pack configurado, o con la migración sin aplicar, no frena el pedido ni reintenta el evento.
        log.error("invoicing_handler_fallo", evento=evento, error=type(exc).__name__)
        return
    if creada is None:
        return
    invoice_id, order_id = creada
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        return
    if estado == PENDIENTE_APROBACION:
        await avisos.avisar(tenant_id, "pendiente_aprobacion", invoice_id, order_id)
    elif estado == REQUIERE_REVISION:
        await avisos.avisar(tenant_id, "requiere_revision", invoice_id, order_id)
    elif estado == "emitiendo":
        from pack_invoicing.jobs import encolar_emision

        encolar_emision(tenant_id, invoice_id)


async def al_pedido_pagado(**payload: Any) -> None:
    """`order.paid`: pago en línea o transferencia comprobada o confirmada por el dueño."""
    await _procesar(payload, evento="order.paid")


async def al_pedido_entregado(**payload: Any) -> None:
    """`order.delivered`: solo actúa para contra entrega; para los demás métodos ya lo cubrió `order.paid`."""
    await _procesar(payload, evento="order.delivered")
