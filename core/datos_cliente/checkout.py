"""Qué datos exige la factura al comprar en la tienda (ADR-0235 §11).

Contrato en un solo sentido: lo implementa el pack de facturación con `BaseModule.requisitos_del_checkout` y lo consulta el de
comercio, sin que ninguno importe al otro. Corre dentro del `tenant_scope` del negocio.
"""

from __future__ import annotations

from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id

log = get_logger(__name__)


async def requisitos_del_checkout() -> frozenset[str]:
    """Claves del perfil que hay que pedir (`tipo_documento`, `id_document`, `email`). Sin facturación, ninguna."""
    from core.plugin_manager import plugin_manager

    if get_current_tenant_id() is None:
        raise RuntimeError("requisitos_del_checkout necesita el tenant_scope del negocio")
    pedidos: set[str] = set()
    for modulo in plugin_manager.list_modules():
        try:
            pedidos |= await modulo.requisitos_del_checkout()
        except Exception as exc:
            # No se frena la venta: la factura queda esperando los datos, como en los demás canales.
            log.warning("requisitos_del_checkout_fallo", plugin_id=str(modulo.id), error=type(exc).__name__)
    return frozenset(pedidos)
