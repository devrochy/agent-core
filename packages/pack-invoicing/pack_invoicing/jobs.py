"""Cron y tarea de la emisión (ADR-0221 §8 y §13, HU-FAC-03).

- `pack_invoicing.emitir`: cada 3 minutos recorre los negocios con algo por hacer (plazo de datos, facturas `emitiendo`,
  archivos faltantes). Es la fuente de verdad: si se pierde un mensaje de la cola, el cron emite igual.
- `emitir_factura`: acelera una emisión puntual (la encola quien deja una factura en `emitiendo`). Recibe solo ids; el
  negocio sale de su argumento y toda consulta va filtrada por él (una factura de otro negocio no se encuentra).

- `pack_invoicing.entregar`: cada 5 minutos entrega por el canal lo ya emitido (ver `entrega.py`).

Ninguno consulta `is_disabled_for_tenant`: lo que ya está `emitiendo` se termina aunque se apague la facturación.
"""

from __future__ import annotations

import uuid

from core.shared.logger import get_logger
from core.tasks.decorators import register_cron, register_task
from core.tasks.queue import task_queue
from pack_invoicing import emision, entrega

PACK_ID = "pack_invoicing"
log = get_logger(__name__)


@register_cron(PACK_ID, "*/3 * * * *")
async def emitir() -> None:
    total = await emision.procesar_todos()
    if total:
        log.info("invoicing_emitir_completado", intentadas=total)


@register_cron(PACK_ID, "*/5 * * * *")
async def entregar() -> None:
    """Manda al cliente, por el mismo chat, el enlace de las facturas ya emitidas. Escribe a clientes: queda detrás del
    interruptor global de envíos y de la pausa de cada negocio."""
    total = await entrega.procesar_todos()
    if total:
        log.info("invoicing_entregar_completado", intentadas=total)


@register_task(PACK_ID)
async def emitir_factura(tenant_id: str, invoice_id: str) -> None:
    try:
        negocio, factura = uuid.UUID(tenant_id), uuid.UUID(invoice_id)
    except ValueError:
        log.warning("invoicing_tarea_ids_invalidos")
        return
    await emision.procesar_factura(negocio, factura)


def encolar_emision(tenant_id: uuid.UUID, invoice_id: uuid.UUID) -> None:
    """Pide emitir ya. Mejor esfuerzo: si el broker falla, el cron lo recoge en 3 minutos."""
    try:
        task_queue.enqueue(f"{PACK_ID}.emitir_factura", tenant_id=str(tenant_id), invoice_id=str(invoice_id))
    except Exception as exc:
        log.warning("invoicing_encolar_fallo", error=type(exc).__name__)
