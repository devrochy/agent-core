"""Crons de pack-payments.

- `comprobar_pagos_pendientes` (cada 15 min): le pregunta a Wompi por los links pendientes de cada negocio y aplica
  lo aprobado (`pack_payments.comprobacion`). Es la red de seguridad del webhook: si el evento se pierde o llega a
  otra URL, el pago se recupera aquí en minutos. Trabajo interno: no escribe a clientes.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import text

from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from core.tasks.decorators import register_cron

log = get_logger(__name__)

PACK_ID = "pack_payments"
CRON_COMPROBAR = f"{PACK_ID}.comprobar_pagos_pendientes"


async def _tenant_ids() -> list[uuid.UUID]:
    async with get_session() as session:
        rows = (await session.execute(text("select id from tenants where deleted_at is null"))).scalars().all()
    return [uuid.UUID(str(raw)) for raw in rows]


async def _comprobar_pagos(ahora: datetime) -> dict[str, int]:
    """La comprobación de cada negocio. Un negocio que falla no frena a los demás."""
    from pack_payments.comprobacion import comprobar_pendientes

    total = {"pendientes": 0, "aplicados": 0}
    for tenant_id in await _tenant_ids():
        try:
            async with tenant_scope(tenant_id):
                resumen = await comprobar_pendientes(ahora=ahora)
        except Exception:
            log.exception("payments_comprobacion_negocio_fallo", tenant_id=str(tenant_id))
            continue
        total["pendientes"] += resumen["pendientes"]
        total["aplicados"] += resumen["aplicados"]
    if total["pendientes"]:
        log.info("payments_comprobacion", **total)
    return total


@register_cron(PACK_ID, "*/15 * * * *")
async def comprobar_pagos_pendientes() -> None:
    await _comprobar_pagos(datetime.now(UTC))
