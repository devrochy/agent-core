"""La foto del pedido (`order/1`) y los montos del documento (ADR-0221 §4 y §10, HU-FAC-03).

Todo en `Decimal`, con dos decimales y redondeo `ROUND_HALF_UP`. Los montos salen del payload del evento, en el servidor:
ninguna tool del agente aporta uno. Una versión de `snapshot` desconocida o un monto ilegible no se corrige ni se
adivina: la factura va a revisión y solo admite descartarse.

IVA (dos casos de F1): el negocio «no responsable de IVA» no suma impuesto; el responsable aplica UNA tarifa con precios
que la incluyen: `impuesto = total × tarifa / (100 + tarifa)`. La fórmula y el redondeo los valida el contador en F0.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

SNAPSHOT_SOPORTADO = "order/1"
TOLERANCIA = Decimal("0.01")
_DOS = Decimal("0.01")
_MAX_RENGLONES = 200
_MAX_TEXTO = 300
_MAX_MONTO = Decimal("99999999999.99")


class FotoIlegible(ValueError):
    """El payload no se puede leer como `order/1` (versión desconocida o un campo roto). `str(exc)` es un código."""


@dataclass(frozen=True, slots=True)
class Renglon:
    description: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal


@dataclass(frozen=True, slots=True)
class Foto:
    order_id: uuid.UUID
    customer_id: uuid.UUID
    conversation_id: uuid.UUID | None
    channel: str | None
    payment_method: str
    currency: str
    subtotal: Decimal
    discount: Decimal
    total: Decimal
    renglones: tuple[Renglon, ...]
    public_order_number: str | None = None

    @property
    def cuadra(self) -> bool:
        """`suma de renglones − descuento = total`, con 0,01 de tolerancia por el redondeo del descuento."""
        if not self.renglones or self.total <= 0:
            return False  # un documento sin renglones o en cero no se emite: lo revisa el dueño
        suma = sum((r.line_total for r in self.renglones), Decimal("0"))
        return abs(suma - self.discount - self.total) <= TOLERANCIA and abs(suma - self.subtotal) <= TOLERANCIA


def dos(valor: Decimal) -> Decimal:
    return valor.quantize(_DOS, rounding=ROUND_HALF_UP)


def _dec(valor: Any, *, minimo: Decimal = Decimal("0")) -> Decimal:
    if isinstance(valor, bool) or valor is None:
        raise FotoIlegible("monto")
    try:
        d = Decimal(str(valor))
    except (InvalidOperation, ValueError):
        raise FotoIlegible("monto") from None
    if not d.is_finite() or d < minimo or d > _MAX_MONTO:
        raise FotoIlegible("monto")
    return dos(d)


def _uuid(valor: Any) -> uuid.UUID:
    try:
        return uuid.UUID(str(valor))
    except (ValueError, AttributeError):
        raise FotoIlegible("id") from None


def _texto(valor: Any, tope: int = _MAX_TEXTO) -> str:
    return str(valor if valor is not None else "")[:tope]


def cliente_fiscal(payload: Mapping[str, Any]) -> uuid.UUID | None:
    """De quién son los datos fiscales, si el pedido lo dice (tienda, ADR-0235 §11). Si no, son los de `customer_id`."""
    try:
        return _uuid(payload.get("fiscal_customer_id")) if payload.get("fiscal_customer_id") else None
    except FotoIlegible:
        return None


def ids_del_payload(payload: Mapping[str, Any]) -> tuple[uuid.UUID, uuid.UUID] | None:
    """`(order_id, customer_id)` si el payload los trae bien: sin ellos no hay fila posible (`NOT NULL`)."""
    try:
        return _uuid(payload.get("order_id")), _uuid(payload.get("customer_id"))
    except FotoIlegible:
        return None


def leer_foto(payload: Mapping[str, Any]) -> Foto:
    """El payload como `Foto`. Lanza `FotoIlegible` (código `snapshot` o `monto`/`id`/`renglones`) si no sirve."""
    if payload.get("snapshot") != SNAPSHOT_SOPORTADO:
        raise FotoIlegible("snapshot")
    crudos = payload.get("lines")
    if not isinstance(crudos, list) or len(crudos) > _MAX_RENGLONES:
        raise FotoIlegible("renglones")
    renglones: list[Renglon] = []
    for r in crudos:
        if not isinstance(r, Mapping):
            raise FotoIlegible("renglones")
        cantidad = r.get("quantity")
        if isinstance(cantidad, bool) or not isinstance(cantidad, int) or not 0 < cantidad <= 100_000:
            raise FotoIlegible("renglones")
        renglones.append(
            Renglon(_texto(r.get("description")) or "Producto", cantidad, _dec(r.get("unit_price")), _dec(r.get("line_total")))
        )
    conversacion = payload.get("conversation_id")
    return Foto(
        order_id=_uuid(payload.get("order_id")),
        customer_id=_uuid(payload.get("customer_id")),
        conversation_id=_uuid(conversacion) if conversacion else None,
        channel=_texto(payload.get("channel"), 40) or None,
        payment_method=_texto(payload.get("payment_method"), 40),
        currency=(_texto(payload.get("currency"), 3).upper() or "COP"),
        subtotal=_dec(payload.get("subtotal")),
        discount=_dec(payload.get("discount")),
        total=_dec(payload.get("total")),
        renglones=tuple(renglones),
        public_order_number=_texto(payload.get("public_order_number"), 40) or None,
    )


def impuesto(total: Decimal, *, responsable_de_iva: bool, tarifa: Decimal) -> tuple[Decimal, Decimal | None]:
    """`(impuesto incluido en el total, tarifa aplicada)`. Un no responsable (o una tarifa en 0) no suma impuesto."""
    if not responsable_de_iva or tarifa <= 0:
        return Decimal("0.00"), None
    return dos(total * tarifa / (Decimal("100") + tarifa)), dos(tarifa)
