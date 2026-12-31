"""Devolver parte de un pedido ya cobrado (HU-MOS-03): sube el inventario y queda en su historia.

No cambia el estado, el pago, el total ni la factura del pedido, y no devuelve dinero. Quien llama entrega el pedido
bloqueado (`FOR UPDATE`): así dos devoluciones a la vez no pasan del límite del renglón.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Mapping
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from sqlalchemy import func, select

from pack_commerce import stock
from pack_commerce.estados_pedido import CONTRAENTREGA, EstadoNoPermitido
from pack_commerce.models import OrderItem, OrderReturn, OrderReturnItem
from pack_commerce.pagos_pedido import CERRADOS, avisar

MotivoDevolucion = Literal["producto_danado", "producto_equivocado", "cliente_desistio", "otro"]


class DevolucionInvalida(Exception):
    """Un renglón que no es del pedido, o más unidades de las que quedan. `campos` dice cuáles."""

    def __init__(self, code: str, mensaje: str, campos: dict[str, str]) -> None:
        super().__init__(mensaje)
        self.code = code
        self.mensaje = mensaje
        self.campos = campos


def huella(order_id: uuid.UUID, cantidades: Mapping[uuid.UUID, int], motivo: str, nota: str | None) -> str:
    contenido = [str(order_id), sorted((str(i), q) for i, q in cantidades.items()), motivo, nota]
    return hashlib.sha256(json.dumps(contenido, ensure_ascii=False).encode()).hexdigest()


async def ya_registrada(session: Any, tenant_id: uuid.UUID, clave: str, contenido: str) -> bool:
    """¿Es un reintento? Con la misma clave y otro contenido, se rechaza."""
    previa = (
        await session.execute(
            select(OrderReturn.request_hash).where(OrderReturn.tenant_id == tenant_id, OrderReturn.idempotency_key == clave)
        )
    ).scalar_one_or_none()
    if previa is None:
        return False
    if previa and previa != contenido:  # vacía si se suprimieron los datos del cliente
        raise EstadoNoPermitido("idempotency_key_en_uso", "Esa clave ya se usó con otro contenido.")
    return True


async def devueltas(session: Any, tenant_id: uuid.UUID, renglones: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Cuántas unidades se han devuelto de cada renglón."""
    if not renglones:
        return {}
    filas = await session.execute(
        select(OrderReturnItem.order_item_id, func.sum(OrderReturnItem.quantity))
        .where(OrderReturnItem.tenant_id == tenant_id, OrderReturnItem.order_item_id.in_(renglones))
        .group_by(OrderReturnItem.order_item_id)
    )
    return {renglon: int(cantidad) for renglon, cantidad in filas.all()}


async def devolver(
    session: Any,
    order: Any,
    cantidades: Mapping[uuid.UUID, int],
    *,
    motivo: MotivoDevolucion,
    nota: str | None,
    actor: uuid.UUID | None,
    clave: str,
) -> OrderReturn:
    if order.status in CERRADOS:
        raise EstadoNoPermitido("order_closed", f"El pedido está {order.status}: sus productos ya volvieron al inventario.")
    # Se cobra y se factura el pedido completo, la contraentrega al entregarla y los demás al pagarlos: devolver antes
    # cobraría lo devuelto.
    if order.payment_method == CONTRAENTREGA:
        if order.status != "entregado":
            raise EstadoNoPermitido("not_returnable", "Este pedido todavía no se ha entregado. Si no se concretó, cancélalo.")
    elif order.payment_status not in ("pagado", "devuelto"):
        raise EstadoNoPermitido("not_returnable", "Este pedido todavía no se ha pagado. Regístrale el pago o cancélalo.")
    renglones = {
        r.id: r
        for r in (
            await session.execute(select(OrderItem).where(OrderItem.tenant_id == order.tenant_id, OrderItem.order_id == order.id))
        ).scalars()
    }
    if ajenos := [i for i in cantidades if i not in renglones]:
        raise DevolucionInvalida(
            "invalid_item", "Hay productos que no son de este pedido.", {str(i): "No es de este pedido." for i in ajenos}
        )
    antes = await devueltas(session, order.tenant_id, list(renglones))
    quedan = {i: r.quantity - antes.get(i, 0) for i, r in renglones.items()}
    if de_mas := {str(i): f"Quedan {quedan[i]} por devolver." for i, q in cantidades.items() if q > quedan[i]}:
        raise DevolucionInvalida("return_exceeds_quantity", "No se puede devolver más de lo que se vendió.", de_mas)

    # Se redondea lo acumulado y no cada parte: devolverlo todo en varias veces suma exactamente lo pagado.
    ya_contado = (
        await session.execute(
            select(func.coalesce(func.sum(OrderReturn.amount), 0)).where(
                OrderReturn.tenant_id == order.tenant_id, OrderReturn.order_id == order.id
            )
        )
    ).scalar_one()
    acumulado = {i: antes.get(i, 0) + cantidades.get(i, 0) for i in renglones}
    devolucion = OrderReturn(
        id=uuid.uuid4(),
        order_id=order.id,
        reason=motivo,
        note=nota,
        amount=max(_valor(order, renglones.values(), acumulado) - ya_contado, Decimal("0")),
        created_by=actor,
        idempotency_key=clave,
        request_hash=huella(order.id, cantidades, motivo, nota),
    )
    session.add(devolucion)
    sin_dato = False
    # En orden de variante, como la venta: así no se bloquea con otro pedido de los mismos productos.
    for renglon in sorted((renglones[i] for i in cantidades), key=lambda r: (str(r.variant_id), str(r.id))):
        cantidad = cantidades[renglon.id]
        repuesto = await stock.reponer_parte(session, renglon.id, cantidad)
        sin_dato = sin_dato or repuesto is None
        session.add(
            OrderReturnItem(return_id=devolucion.id, order_item_id=renglon.id, quantity=cantidad, restocked=repuesto)
        )
    await session.flush()  # antes de avisar, que se traga los errores: una clave repetida tiene que llegar a quien llama
    if sin_dato:
        await avisar(session, order, "devolucion_sin_dato", clave=str(devolucion.id))
    return devolucion


def _valor(order: Any, renglones: Iterable[Any], devuelto: Mapping[uuid.UUID, int]) -> Decimal:
    """Lo que el cliente pagó por esas unidades: el descuento del pedido se reparte entre todos sus productos."""
    precios = {r.id: Decimal(str(r.unit_price)) for r in renglones}
    subtotal = sum((precios[r.id] * r.quantity for r in renglones), Decimal("0"))
    if not subtotal:
        return Decimal("0")
    pagado = min(Decimal(str(order.total or 0)), subtotal)  # el total puede traer algo más que productos
    bruto = sum((precios[i] * q for i, q in devuelto.items()), Decimal("0"))
    return (bruto * pagado / subtotal).quantize(Decimal("0.01"), ROUND_HALF_UP)
