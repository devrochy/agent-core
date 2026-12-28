"""La factura de un pedido, para quien lo compró en la tienda (ADR-0235 §11).

Contrato en un solo sentido, como `checkout.requisitos_del_checkout`: lo implementa el pack de facturación con
`BaseModule.documento_del_pedido` y lo consulta el de comercio, sin que ninguno importe al otro.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal

from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id

log = get_logger(__name__)

TipoDeDocumento = Literal["factura", "comprobante", "prueba"]


@dataclass(frozen=True, slots=True)
class DocumentoDelPedido:
    tipo: TipoDeDocumento  # un comprobante interno nunca se llama factura
    listo: bool  # emitido y con su PDF guardado
    enlace: str | None = None  # firmado; solo si se pidió y está listo


async def documento_del_pedido(order_id: uuid.UUID, *, enlace_s: int | None = None) -> DocumentoDelPedido | None:
    """El documento de ese pedido en el negocio del `tenant_scope`. Con `enlace_s`, trae un enlace nuevo que dura eso.

    Quien llama ya comprobó que se puede mostrar. Sin facturación, o si la consulta falla, `None`."""
    from core.plugin_manager import plugin_manager

    if get_current_tenant_id() is None:
        raise RuntimeError("documento_del_pedido necesita el tenant_scope del negocio")
    for modulo in plugin_manager.list_modules():
        try:
            documento = await modulo.documento_del_pedido(order_id, enlace_s=enlace_s)
        except Exception as exc:
            log.warning("documento_del_pedido_fallo", plugin_id=str(modulo.id), error=type(exc).__name__)
            continue
        if documento is not None:
            return documento
    return None
