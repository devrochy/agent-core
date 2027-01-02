"""El chat dentro de la tienda: qué cambia para el agente y cómo propone productos (HU-TDA-12, ADR-0235).

En la tienda se compra con el carrito. El chat deja de tomar pedidos y solo prepara productos: el comprador los agrega
con el botón de la tarjeta y paga en la página.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from core.db.session import get_session
from core.mcp.types import ReglasDeSuperficie
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_commerce.foto_pedido import texto_descripcion

from . import asistente, checkout, direccion, servicio
from .configuracion import leer

log = get_logger(__name__)

NOMBRE = "tienda"
ACCION = "agregar_al_carrito"
VERSION_DEL_MENSAJE = 1
_MAX_NOMBRE = 120

REGLAS = ReglasDeSuperficie(
    acciones_cerradas=frozenset(
        {"generar_cotizacion", "aplicar_promocion", "confirmar_cotizacion", "crear_pedido", "agregar_item_pedido"}
    ),
    # Con el pedido ya creado la tarea sigue hasta pagarse: cobrar lo ya pedido no es otra venta.
    procedimientos_cerrados={"pack_commerce.tomar_pedido": "order_id"},
    playbooks={"ventas": "tienda"},
)


async def origen(subdominio: str) -> str | None:
    """El origen de la tienda si esa dirección es de este negocio. Una anterior también vale, y responde el de la vigente:
    la página pudo abrirse antes del cambio."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        return None
    estado = await servicio.estado(tenant_id)
    if estado.tienda is None or not estado.subdominio:
        return None
    if subdominio != estado.subdominio:
        async with get_session() as session:
            if await direccion.propio(session, tenant_id, estado.tienda.id, subdominio) is None:
                return None
    return asistente.sitios(estado.subdominio)[0]


async def reglas() -> ReglasDeSuperficie | None:
    """Rigen si hoy se puede comprar con el carrito; si no, el chat atiende como siempre. Ante la duda, rigen."""
    tenant_id = get_current_tenant_id()
    try:
        if tenant_id is None:
            return REGLAS
        estado = await servicio.estado(tenant_id)
        if estado.tienda is None or estado.tienda.status != "publicada" or estado.publicada is None:
            return None
        if not servicio.con_asistente(estado):
            return None
        config = leer(estado.publicada.config, estado.publicada.schema_version)
        # `estricto`: si no se pudo saber quién atiende, no es que no se pueda comprar.
        compra = await checkout.compra(tenant_id, config, fresca=False, estricto=True)
        return REGLAS if compra is not None else None
    except Exception as exc:
        log.warning("tienda_superficie_sin_comprobar", tenant_id=str(tenant_id), error=type(exc).__name__)
        return REGLAS


async def cotizar(renglones: Sequence[checkout.RenglonIn]) -> checkout.Cotizacion | None:
    """Los precios y estados que mostraría el carrito, o `None` sin tienda."""
    tenant_id = get_current_tenant_id()
    estado = await servicio.estado(tenant_id) if tenant_id is not None else None
    if tenant_id is None or estado is None or not estado.subdominio:
        return None
    return await checkout.cotizar(tenant_id, estado.subdominio, renglones)


def nombre_de(renglon: checkout.RenglonCotizado) -> str:
    return texto_descripcion(renglon.nombre or "", renglon.atributos)[:_MAX_NOMBRE]


def tarjeta(cotizacion: checkout.Cotizacion, dinero: Any) -> dict[str, Any]:
    """El interactivo que propone los productos. `body` se lee completo donde no haya botón."""
    lineas = [f"{r.cantidad} x {nombre_de(r)}: {dinero(r.subtotal)}" for r in cotizacion.renglones]
    return {
        "type": "accion_de_pagina",
        "body": "\n".join([*lineas, f"Total: {dinero(cotizacion.total)}"]),
        "button": "Agregar al carrito",
        "accion": ACCION,
        "datos": {
            "version": VERSION_DEL_MENSAJE,
            "renglones": [{"variante_id": str(r.variante_id), "cantidad": r.cantidad} for r in cotizacion.renglones],
        },
    }
