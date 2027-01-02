"""El comprador de la tienda y la cuota de clientes del plan (HU-TDA-07, ADR-0235 §5).

- **Nace provisional.** Hasta que uno de sus pedidos se confirma o se paga, no sale en Clientes ni suma en la cuota: un
  envío masivo de pedidos falsos no llena la lista ni deja sin cupo al WhatsApp del negocio.
- **No se busca ni se une por teléfono.** Nadie verificó ese número: quien escribe uno ajeno no ve ni toca nada del otro.
- **Al comprar de verdad cuenta una sola vez.** Si su teléfono ya cuenta por otro cliente, se muestra pero no suma.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import text

from core.db.models import Customer
from core.memory import facts
from core.shared.logger import get_logger

log = get_logger(__name__)

CANAL = "web"
PREFIJO = "tienda:"


async def crear(session: Any, tenant_id: uuid.UUID, *, perfil: dict[str, str]) -> Customer:
    """El cliente web de esta compra. `contact_phone` queda vacío: el core lo usa para cruzar canales y ese número lo
    escribió un desconocido. Facturación lee el contacto del perfil."""
    comprador = Customer(
        tenant_id=tenant_id,
        channel=CANAL,
        external_id=f"{PREFIJO}{uuid.uuid4()}",
        name=perfil["name"],
        provisional=True,
        cuenta_en_cuota=False,
    )
    session.add(comprador)
    await session.flush()
    # Por la memoria gobernada (ADR-0114): así la revocación, la retención y el olvido encuentran estos datos.
    await facts.escribir_hechos(
        session, tenant_id=tenant_id, customer_id=comprador.id, namespace=facts.PERFIL, valores=perfil, source="human"
    )
    return comprador


async def contar(session: Any, order: Any) -> None:
    """El pedido se confirmó o se pagó: su comprador deja de ser provisional y, si su teléfono no cuenta ya por otro
    cliente, suma en la cuota. Va en la transacción de quien llama, con el pedido bloqueado, y nunca la frena por el
    tope del plan: la venta ya ocurrió."""
    if order.buyer_customer_id is None:
        return
    datos = {"t": order.tenant_id, "c": order.buyer_customer_id, "telefono": order.buyer_phone or ""}
    if order.buyer_phone:
        # Dos pedidos del mismo teléfono que se confirman a la vez: el segundo espera y ve al primero.
        await session.execute(
            text("select pg_advisory_xact_lock(hashtextextended(cast(:c as text), 0))"),
            {"c": f"tienda:comprador:{order.tenant_id}:{order.buyer_phone}"},
        )
    # Vinculado a WhatsApp: ya suma quien escribió, aunque sea de otro número.
    ya_cuenta = order.linked_at is not None or (bool(order.buyer_phone) and (await session.execute(_YA_CUENTA, {**datos, **_formas(order.buyer_phone)})).scalar())
    await session.execute(
        text(
            # Es cliente desde ahora: con la fecha de la compra, la sincronización de la app ya lo habría pasado de largo.
            "update customers set created_at = case when provisional then clock_timestamp() else created_at end, "
            "provisional = false, cuenta_en_cuota = cuenta_en_cuota or :cuenta "
            "where tenant_id = :t and id = :c and deleted_at is null"
        ),
        {"t": datos["t"], "c": datos["c"], "cuenta": not ya_cuenta},
    )


def _formas(telefono: str) -> dict[str, Any]:
    """Cómo puede estar escrito ese número en otro cliente: con indicativo o, si es de Colombia, sin él."""
    telefono = telefono.lstrip("+")
    return {"formas": [telefono, telefono[2:]] if telefono.startswith("57") and len(telefono) == 12 else [telefono]}


# Un `@lid` de WhatsApp no es un teléfono (HU-CONN-34): sus dígitos coincidirían con el de otra persona por azar.
_YA_CUENTA = text(
    r"""
    select exists (
        select 1 from customers k
         where k.tenant_id = :t and k.id <> :c and k.deleted_at is null and k.cuenta_en_cuota
           and (
                regexp_replace(coalesce(k.contact_phone, ''), '\D', '', 'g') = any(:formas)
                and k.external_id not like '%@lid'
                or k.channel in ('whatsapp', 'manual') and k.external_id not like '%@%'
                and regexp_replace(k.external_id, '\D', '', 'g') = any(:formas)
           )
    ) or exists (
        select 1 from pack_commerce_orders o
          join customers k on k.id = o.buyer_customer_id and k.tenant_id = o.tenant_id
         where o.tenant_id = :t and o.buyer_phone = :telefono and k.id <> :c and k.deleted_at is null and k.cuenta_en_cuota
    )
    """
)
