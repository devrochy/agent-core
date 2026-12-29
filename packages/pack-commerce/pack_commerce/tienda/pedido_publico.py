"""Lo que un comprador puede hacer con su pedido: ver en qué va, pagarlo en línea y bajar su factura (HU-TDA-08, ADR-0235 §4, §6 y §8).

- **El token es la única llave.** Se busca `(tenant_id, public_token_hash)` dentro del negocio ya resuelto: el número del
  pedido no abre nada y un token de otra tienda responde el mismo 404 que uno inventado.
- **Consultar no cambia nada.** Volver de la pasarela no prueba un pago: `pagado` lo pone solo `aplicar_pago`.
- **Un solo punto pide el link,** en el primer intento y en los reintentos, siempre fuera de una transacción. Antes le
  pregunta a la pasarela qué pasó con los anteriores: con un pago en proceso (PSE) o sin respuesta no entrega ninguno,
  porque el comprador podría pagar dos veces. Si la pasarela falla, el pedido sigue ahí y se puede repetir.
- No se devuelve la dirección, el documento, el teléfono ni el correo. La factura sí puede traerlos: se descarga aparte,
  con la misma llave y un enlace corto.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from core.api.errors import ApiError
from core.datos_cliente.documento import TipoDeDocumento, documento_del_pedido
from core.db.session import get_session
from core.shared.exceptions import PluginError
from core.shared.logger import get_logger
from pack_commerce.estados_pedido import (
    MARGEN_DEL_LINK,
    TRANSFERENCIA,
    por_transferir,
    vencimiento_del_link,
)
from pack_commerce.formas_de_pago import PAGO_EN_LINEA
from pack_commerce.foto_pedido import moneda_del_negocio
from pack_commerce.models import Order, OrderItem
from pack_commerce.pagos_pedido import aplicar_pago, nuevo_intento
from pack_commerce.vivos import pedido_vivo

from . import direccion, transferencia
from .checkout import huella_del_token

log = get_logger(__name__)

_MINIMO_POR_DELANTE: timedelta = MARGEN_DEL_LINK
ENLACE_S = 15 * 60  # la factura trae datos personales: su enlace dura poco
TURNO_S = 45  # de a un link por pedido; más que lo que se espera a la pasarela
_TOPE_PASARELA_S = 30
_TOKEN = re.compile(r"[0-9a-f]{64}")

Situacion = Literal[
    "por_pagar", "pago_rechazado", "por_transferir", "comprobante_rechazado", "por_confirmar", "confirmado", "pagado", "en_revision", "devuelto",
    "despachado", "entregado", "cancelado", "vencido",
]


class RenglonDelPedido(BaseModel):
    variante_id: uuid.UUID
    descripcion: str | None
    cantidad: int
    precio: str


class DocumentoPublico(BaseModel):
    tipo: TipoDeDocumento = Field(description="Un `comprobante` o un documento de `prueba` no son una factura.")
    listo: bool = Field(description="Ya se puede descargar con `POST …/pedidos/documento`. Si no, el negocio la prepara.")


class TransferenciaPublica(BaseModel):
    puede_escribir: bool = Field(
        description="Hoy se puede pedir el enlace de WhatsApp con `POST …/pedidos/codigo`. `false` si el negocio no está atendiendo."
    )
    vinculado: bool = Field(description="El comprador ya escribió: el pedido sigue por WhatsApp.")


class PedidoPublico(BaseModel):
    numero: str
    situacion: Situacion = Field(
        description="`por_pagar` también mientras la pasarela confirma: volver de pagar no es un pago. `en_revision`: el "
        "negocio está mirando un pago. `comprobante_rechazado`: la transferencia no coincidió y se puede corregir."
    )
    pagado: bool = Field(description="El pago está confirmado, aunque el pedido se haya cancelado después.")
    moneda: str
    total: str
    entrega: str
    metodo_pago: str
    vence_en: datetime | None = Field(description="Hasta cuándo se apartan los productos. Nulo: ya no vence.")
    paga_hasta: datetime | None = Field(description="Hasta cuándo se puede pagar en línea.")
    puede_pagar: bool = Field(description="Hoy se puede pedir la página de pago con `POST …/pedidos/pago`.")
    transferencia: TransferenciaPublica | None = Field(description="Solo si espera una transferencia. Nulo en los demás casos.")
    documento: DocumentoPublico | None = Field(description="La factura del pedido. Nulo: no hay, o todavía no se empezó.")
    renglones: list[RenglonDelPedido]


class PagoDelPedido(BaseModel):
    url: str = Field(description="Página de la pasarela. Al terminar vuelve a `/pedido/{numero}` de la tienda.")


class DescargaDelDocumento(BaseModel):
    url: str = Field(description="Enlace al PDF que vence en 15 minutos o menos. Se pide uno en cada descarga.")


def _situacion(order: Any) -> Situacion:
    if order.payment_status in ("devuelto", "en_revision"):
        return order.payment_status
    if order.status in ("despachado", "entregado", "cancelado"):
        return order.status
    if order.status == "expirado":
        return "vencido"
    if order.payment_status == "pagado":
        return "pagado"
    if order.payment_method == PAGO_EN_LINEA:
        return "pago_rechazado" if order.payment_status == "rechazado" else "por_pagar"
    if order.payment_method == TRANSFERENCIA:
        return "comprobante_rechazado" if order.payment_status == "rechazado" else "por_transferir"
    return "confirmado" if order.confirmed_at is not None else "por_confirmar"


def _paga_hasta(order: Any) -> datetime | None:
    """Mientras se pueda pagar en línea; si no, nulo."""
    if order.payment_method != PAGO_EN_LINEA or _situacion(order) not in ("por_pagar", "pago_rechazado"):
        return None
    return vencimiento_del_link(order)


def _en_plazo(order: Any, ahora: datetime) -> bool:
    hasta = _paga_hasta(order)
    return hasta is not None and ahora < hasta


def _se_puede_pagar(order: Any, ahora: datetime) -> bool:
    hasta = _paga_hasta(order)
    if hasta is None:
        return False
    # La pasarela no crea un link con tan poco tiempo por delante; uno ya creado sirve hasta que vence.
    return ahora < (hasta if order.payment_link_url else hasta - _MINIMO_POR_DELANTE)


async def _por_token(session: Any, tenant_id: uuid.UUID, token: str) -> Order:
    order = None
    if _TOKEN.fullmatch(token):
        order = (
            await session.execute(
                select(Order).where(
                    Order.tenant_id == tenant_id,
                    Order.public_token_hash == huella_del_token(token),
                    Order.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
    if order is None:
        raise ApiError(404, "pedido_no_encontrado", "No encontramos ese pedido.")
    return order


async def ver(tenant_id: uuid.UUID, token: str) -> PedidoPublico:
    from core.payments import capacidad_de_pagos

    moneda = await moneda_del_negocio()
    cobra = await capacidad_de_pagos() is not None  # con el pago en línea apagado no se entregan links
    async with get_session() as session:
        order = await _por_token(session, tenant_id, token)
    transferible = None
    if por_transferir(order, datetime.now(UTC)):
        transferible = TransferenciaPublica(
            puede_escribir=await transferencia.disponible(tenant_id, fresca=False, order=order),
            vinculado=order.linked_at is not None,
        )
    documento = await documento_del_pedido(order.id)
    if documento and not documento.listo and _situacion(order) in ("cancelado", "devuelto", "vencido"):
        documento = None  # no se promete la factura de una venta que se deshizo; la ya emitida sí se descarga
    async with get_session() as session:
        renglones = (
            await session.execute(
                select(OrderItem)
                .where(OrderItem.tenant_id == tenant_id, OrderItem.order_id == order.id)
                .order_by(OrderItem.description, OrderItem.id)
            )
        ).scalars().all()
        espera = order.status == "abierto" and order.payment_status != "pagado" and order.confirmed_at is None
        return PedidoPublico(
            numero=order.public_order_number,
            situacion=_situacion(order),
            pagado=order.payment_status == "pagado",
            moneda=moneda,
            total=f"{Decimal(str(order.total)):.2f}",
            entrega=order.delivery_method,
            metodo_pago=order.payment_method,
            vence_en=order.expires_at if espera else None,
            paga_hasta=_paga_hasta(order),
            puede_pagar=cobra and _se_puede_pagar(order, datetime.now(UTC)),
            transferencia=transferible,
            documento=DocumentoPublico(tipo=documento.tipo, listo=documento.listo) if documento else None,
            renglones=[
                RenglonDelPedido(
                    variante_id=r.variant_id,
                    descripcion=r.description,
                    cantidad=r.quantity,
                    precio=f"{Decimal(str(r.unit_price)):.2f}",
                )
                for r in renglones
            ],
        )


async def del_token(tenant_id: uuid.UUID, token: str) -> Order:
    async with get_session() as session:
        return await _por_token(session, tenant_id, token)


async def descargar(order: Order) -> DescargaDelDocumento:
    """Un enlace nuevo a la factura de un pedido cuya llave ya se comprobó."""
    documento = await documento_del_pedido(order.id, enlace_s=ENLACE_S)
    if documento is None or documento.enlace is None:
        raise ApiError(409, "documento_no_disponible", "Todavía no se puede descargar. Intenta de nuevo en unos minutos.")
    return DescargaDelDocumento(url=documento.enlace)


async def pagable(tenant_id: uuid.UUID, token: str) -> Order:
    """El pedido de ese token, si todavía se puede pagar en línea."""
    async with get_session() as session:
        order = await _por_token(session, tenant_id, token)
    # Si no alcanza el tiempo para un link nuevo lo dice `create_link`: puede haber uno creado que no quedó anotado aquí.
    if not _en_plazo(order, datetime.now(UTC)):
        raise ApiError(409, "no_se_puede_pagar", "Este pedido ya no se puede pagar en línea.")
    return order


async def pedir_link(tenant_id: uuid.UUID, order: Order, subdominio: str) -> PagoDelPedido:
    """El link vigente del pedido o uno nuevo. Sin ninguna sesión abierta: habla con la pasarela."""
    from core.payments import (
        EN_REVISION,
        MONTO_BAJO_MINIMO,
        SIN_PASARELA,
        SIN_TIEMPO,
        YA_PAGADO,
        PaymentCapabilityError,
        capacidad_de_pagos,
        comprobar,
        crear_link_con_vencimiento,
    )

    capacidad = await capacidad_de_pagos()
    vence = vencimiento_del_link(order)
    if capacidad is None or vence is None:
        raise _no_cobra()
    referencia = order.public_order_number
    regreso = f"{direccion.url_de(subdominio)}/pedido/{referencia}"
    try:
        async with asyncio.timeout(_TOPE_PASARELA_S):
            previo = (await comprobar([referencia]))[referencia]
            if previo.estado == "sin_pago":
                link = await crear_link_con_vencimiento(
                    capacidad,
                    expires_at=vence,
                    return_url=regreso if regreso.startswith("https://") else None,
                    reference=referencia,
                    amount=float(order.total),
                    description=f"Pedido {referencia}",
                    method="online",
                )
    except PaymentCapabilityError as exc:
        if exc.code in (YA_PAGADO, EN_REVISION):
            raise _pago_recibido() from exc
        if exc.code == SIN_TIEMPO:
            raise ApiError(409, "sin_tiempo", "Queda muy poco tiempo para pagar este pedido. Haz uno nuevo.") from exc
        log.warning("tienda_link_de_pago_rechazado", order_id=str(order.id), code=exc.code)
        raise (_no_cobra() if exc.code in (SIN_PASARELA, MONTO_BAJO_MINIMO) else _sin_pasarela()) from exc
    except (PluginError, TimeoutError) as exc:  # no respondió: ni se sabe si hubo link
        log.warning("tienda_pasarela_sin_respuesta", order_id=str(order.id))
        raise _sin_pasarela() from exc
    if previo.estado == "en_proceso":
        raise ApiError(409, "pago_en_proceso", "Tu pago está en proceso. Espera la respuesta del banco antes de pagar otra vez.")
    if previo.estado in ("aprobado", "monto_distinto"):
        # Se perdió el aviso de la pasarela. Un monto distinto no emite evento: sin esto el pedido no se enteraría.
        async with get_session() as session:
            actual = await pedido_vivo(session, order.id, tenant_id, bloquear=True)
            if actual is not None:
                await aplicar_pago(session, actual, previo.estado, monto=previo.monto, pago=previo.pago)
        raise _pago_recibido()
    if previo.estado == "desconocido" or not link.url:
        raise _sin_pasarela()
    async with get_session() as session:
        actual = await pedido_vivo(session, order.id, tenant_id, bloquear=True)
        # Pudo pagarse, vencer o reabrirse con otro plazo mientras respondía la pasarela.
        if actual is None or not _en_plazo(actual, datetime.now(UTC)) or actual.expires_at != order.expires_at:
            raise ApiError(409, "no_se_puede_pagar", "Este pedido cambió. Revisa cómo quedó.")
        actual.payment_reference, actual.payment_link_url = referencia, link.url
        nuevo_intento(actual)
    return PagoDelPedido(url=link.url)


def _no_cobra() -> ApiError:
    return ApiError(409, "no_se_puede_pagar", "El negocio no está recibiendo pagos en línea. Escríbele para acordar el pago.")


def _pago_recibido() -> ApiError:
    return ApiError(409, "pago_recibido", "Ya recibimos un pago de este pedido. Lo estamos confirmando.")


def _sin_pasarela() -> ApiError:
    return ApiError(
        503, "pasarela_no_disponible", "No pudimos abrir el pago. Tu pedido sigue apartado: intenta de nuevo.", headers={"Retry-After": "5"}
    )
