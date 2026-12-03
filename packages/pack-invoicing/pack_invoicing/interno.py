"""Emisor interno: el comprobante de un negocio sin proveedor (ADR-0221 §7, §8 y §11, HU-FAC-02).

No es un adaptador: necesita la sesión de base de datos para numerar y no sale a red. Numera con
`pack_invoicing_next_seq(tenant, prefijo)` (UPSERT atómico) **en la misma transacción que pasa la factura a `emitida`**:
una factura descartada, o un reintento del mismo pedido que no llegó a commit, no consume número. Dos emisiones
simultáneas del mismo `(negocio, prefijo)` se serializan en el candado de la fila del contador, así que los números salen
consecutivos, únicos y sin huecos.
"""

from __future__ import annotations

import dataclasses
import uuid
from dataclasses import dataclass

from sqlalchemy import text

from core.db.session import get_session
from core.shared.facturacion_simulada import simulado_permitido
from core.shared.tenant import get_current_tenant_id
from pack_invoicing.documento import COMPROBANTE_INTERNO, PREFIJO_SIMULADO, SIMULADO, Documento
from pack_invoicing.pdf import generar_pdf


@dataclass(frozen=True, slots=True)
class Emitido:
    """El documento ya numerado y su PDF, listos para guardarse en la fila de la factura."""

    documento: Documento
    numero: int
    pdf: bytes


async def numerar(prefijo: str) -> int:
    """Siguiente consecutivo del negocio actual para `prefijo`, dentro de la transacción en curso del llamador.

    Usa la sesión del contexto: si el llamador abre otra sesión, el número se confirma aparte. Para que el consecutivo
    quede atado a `emitida`, el servicio de emisión llama esto desde la sesión que actualiza la factura."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("facturación: usar dentro de tenant_scope()")
    async with get_session() as session:
        return await numerar_en(session, tenant_id, prefijo)


async def numerar_en(session, tenant_id: uuid.UUID, prefijo: str) -> int:  # type: ignore[no-untyped-def]
    """Igual que `numerar`, sobre una sesión que ya tiene el negocio fijado (la misma de la actualización a `emitida`)."""
    fila = await session.execute(text("select pack_invoicing_next_seq(:t, :p)"), {"t": tenant_id, "p": prefijo})
    return int(fila.scalar_one())


def _con_numero(doc: Documento, numero: int) -> Documento:
    return dataclasses.replace(doc, number=str(numero))


async def emitir_interno(doc: Documento, *, session=None) -> Emitido:  # type: ignore[no-untyped-def]
    """Numera y genera el PDF de un comprobante interno. Sin red. `session` es la transacción que marca `emitida`."""
    if doc.document_type != COMPROBANTE_INTERNO:
        raise ValueError("el emisor interno solo emite comprobante_interno")
    if not doc.prefix or doc.prefix.upper() == PREFIJO_SIMULADO:
        # `SIM` es del simulado: mezclarlo con los comprobantes internos rompería las dos numeraciones.
        raise ValueError("prefijo no válido para un comprobante interno")
    if session is not None:
        tenant_id = get_current_tenant_id()
        if tenant_id is None:
            raise RuntimeError("facturación: usar dentro de tenant_scope()")
        numero = await numerar_en(session, tenant_id, doc.prefix)
    else:
        numero = await numerar(doc.prefix)
    numerado = _con_numero(doc, numero)
    return Emitido(documento=numerado, numero=numero, pdf=generar_pdf(numerado))


async def emitir_simulado_numerado(doc: Documento, *, session=None) -> Emitido:  # type: ignore[no-untyped-def]
    """Numera con el prefijo y el contador propios `SIM` y genera el PDF con la marca de agua (lo usa el simulado)."""
    if doc.document_type != SIMULADO:
        raise ValueError("solo un documento simulado lleva prefijo SIM")
    if not simulado_permitido():
        # Defensa en profundidad: el gate también está en la fábrica, pero esta función es pública.
        raise ValueError("el simulado no está permitido en este ambiente")
    base = dataclasses.replace(doc, prefix=PREFIJO_SIMULADO)
    if session is not None:
        tenant_id = get_current_tenant_id()
        if tenant_id is None:
            raise RuntimeError("facturación: usar dentro de tenant_scope()")
        numero = await numerar_en(session, tenant_id, PREFIJO_SIMULADO)
    else:
        numero = await numerar(PREFIJO_SIMULADO)
    numerado = _con_numero(base, numero)
    return Emitido(documento=numerado, numero=numero, pdf=generar_pdf(numerado))
