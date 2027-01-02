"""Lo que sobrevive en otros negocios al purgar uno (ADR-0214 §1).

`purge_tenant` borra las filas del negocio purgado. Quedan fuera dos rastros que son de OTRO negocio: su nombre en el
referido de quien lo trajo, y las atribuciones vigentes de su código en el vendedor. Cada escritura va bajo el
`tenant_scope` del dueño de la fila. Idempotente: se puede repetir con solo el id del negocio ya purgado.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text, update

from core.db.models import Referral, ReferralAttribution
from core.db.session import get_session
from core.provisioning.vendedores import vendedores_configurados
from core.shared.tenant import tenant_scope

NOMBRE_ANONIMO = "Negocio eliminado"


async def olvidar_negocio_purgado(purgado: uuid.UUID) -> None:
    """Anonimiza el nombre del negocio purgado en su referidor y descarta las atribuciones de su código."""
    async with get_session() as session:
        fila = (
            await session.execute(text("SELECT id, tenant_id FROM referral_del_negocio(:t)"), {"t": str(purgado)})
        ).one_or_none()
    if fila is not None:
        async with tenant_scope(fila.tenant_id):
            async with get_session() as session:
                await session.execute(
                    update(Referral)
                    .where(Referral.tenant_id == fila.tenant_id, Referral.id == fila.id)
                    .values(referido_nombre=NOMBRE_ANONIMO)
                )
    for vendedor in sorted(vendedores_configurados() - {purgado}):
        async with tenant_scope(vendedor):
            async with get_session() as session:
                await session.execute(
                    update(ReferralAttribution)
                    .where(
                        ReferralAttribution.tenant_id == vendedor,
                        ReferralAttribution.referidor_tenant_id == purgado,
                        ReferralAttribution.estado == "vigente",
                    )
                    .values(estado="descartada")
                )
