"""El documento de un pedido en la página de la tienda (ADR-0235 §11, HU-TDA-08).

Quien compra en la tienda no tiene chat: descarga su documento desde la página del pedido. Comercio valida la llave del
pedido y pregunta por el contrato del core; aquí solo se mira la factura de ESE pedido en ESTE negocio.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from core.datos_cliente.documento import DocumentoDelPedido, TipoDeDocumento
from core.db.session import get_session
from core.shared.tenant import get_current_tenant_id
from pack_invoicing import archivos, emisor
from pack_invoicing.documento import COMPROBANTE_INTERNO, SIMULADO
from pack_invoicing.estados import DESCARTADA, EMITIDA, EMITIENDO
from pack_invoicing.models import Factura


def _tipo(document_type: str | None) -> TipoDeDocumento:
    if document_type == COMPROBANTE_INTERNO:
        return "comprobante"
    return "prueba" if document_type == SIMULADO else "factura"


async def documento(order_id: uuid.UUID, *, enlace_s: int | None = None) -> DocumentoDelPedido | None:
    """Sin factura o descartada, nada. Los demás estados son «en preparación»: el motivo es asunto del negocio."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("facturación: usar dentro de tenant_scope()")
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Factura.status, Factura.document_type, Factura.pdf_key).where(
                    Factura.tenant_id == tenant_id, Factura.order_id == order_id
                )
            )
        ).one_or_none()
    if fila is None or fila.status == DESCARTADA:
        return None
    if fila.status not in (EMITIDA, EMITIENDO) and not (await emisor.obtener()).enabled:
        return None  # con Facturación apagada no va a salir: no se promete
    if fila.status != EMITIDA or not fila.pdf_key:
        return DocumentoDelPedido(tipo=_tipo(fila.document_type), listo=False)
    enlace = None
    if enlace_s is not None:
        enlace = archivos.enlace(await archivos.slug_del_negocio(), fila.pdf_key, enlace_s)
    return DocumentoDelPedido(tipo=_tipo(fila.document_type), listo=True, enlace=enlace)
