"""Marketing por WhatsApp en el core (HU-CHAN-03, ADR-0229): la fuente única de consentimiento y de topes.

Lo usan el envío a un segmento de Clientes (`core.admin.envios_segmento`, HU-CRM-06) y los avisos de pack
de categoría `marketing` (`core.composicion.avisos_de_pack` → `core.gateway.event_notices`, p. ej. las alertas de
HU-INMO-22). Un pack no guarda consentimiento propio ni importa `core.admin`: lo decide esta capa.

Reglas (ADR-0150, ADR-0229):
- Solo recibe quien tiene la última fila de `customer_consents` (propósito `promociones`) en `otorgado`.
  Sin fila no hay consentimiento; `revocado` (baja) manda sobre todo lo anterior.
- Siempre una plantilla `MARKETING` aprobada, nunca texto libre, con la ventana abierta o cerrada.
- Tope por cliente: cuántas plantillas de marketing recibió en los últimos N días.
- Fuera de producción real solo reciben los números de `SEGMENT_SEND_ALLOWLIST`.
"""

from __future__ import annotations

import re
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select

from core.db.models import Conversation, CustomerConsent, Message, MessageTemplate, utcnow

PROPOSITO = "promociones"
CATEGORIA_MARKETING = "MARKETING"
# Tope por defecto si el aviso no declara uno: el mismo criterio de ADR-0150 §5 (una promoción cada 7 días).
TOPE_SEMANAL_POR_DEFECTO = 1
VENTANA_DEL_TOPE = timedelta(days=7)


def digitos(texto: str | None) -> str:
    return re.sub(r"\D", "", texto or "")


def lista_permitida() -> set[str] | None:
    """Números permitidos fuera de producción real, o `None` si no hay guarda (producción).

    Hay guarda en desarrollo y en test (`QA_TESTERS_ENABLED`); con la lista vacía no sale nada."""
    from core.config import get_settings

    settings = get_settings()
    if settings.app_env == "production" and not settings.qa_testers_enabled:
        return None
    return {d for d in (digitos(n) for n in settings.segment_send_allowlist.split(",")) if d}


async def estados_de_consentimiento(session: Any, tenant_id: uuid.UUID, customer_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Último estado (`otorgado`/`revocado`) por cliente; sin fila = sin consentimiento."""
    if not customer_ids:
        return {}
    filas = (
        await session.execute(
            select(CustomerConsent.customer_id, CustomerConsent.estado)
            .where(
                CustomerConsent.tenant_id == tenant_id,
                CustomerConsent.proposito == PROPOSITO,
                CustomerConsent.customer_id.in_(customer_ids),
            )
            .distinct(CustomerConsent.customer_id)
            .order_by(CustomerConsent.customer_id, CustomerConsent.created_at.desc(), CustomerConsent.id.desc())
        )
    ).all()
    return {cid: estado for cid, estado in filas}


async def tiene_consentimiento(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> bool:
    return (await estados_de_consentimiento(session, tenant_id, [customer_id])).get(customer_id) == "otorgado"


async def plantillas_de_marketing_recibidas(
    session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID, *, dias: int = 7
) -> int:
    """Plantillas de marketing que el cliente recibió (o están en cola) en los últimos `dias`.

    Cuenta mensajes salientes no fallidos cuya plantilla es de categoría `MARKETING` en la conversación
    del cliente, sean de un envío a segmento o de un aviso de pack: el tope es por cliente, no por origen."""
    desde = utcnow() - timedelta(days=dias)
    nombres = select(MessageTemplate.name).where(
        MessageTemplate.tenant_id == tenant_id, func.upper(MessageTemplate.category) == CATEGORIA_MARKETING
    )
    return int(
        (
            await session.execute(
                select(func.count(Message.id))
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Message.tenant_id == tenant_id,
                    Conversation.tenant_id == tenant_id,
                    Conversation.customer_id == customer_id,
                    Message.direction == "outbound",
                    Message.status != "failed",
                    Message.created_at >= desde,
                    Message.template_name.in_(nombres),
                )
            )
        ).scalar_one()
    )


async def clientes_con_marketing_reciente(
    session: Any, tenant_id: uuid.UUID, customer_ids: list[uuid.UUID], *, dias: int = 7
) -> set[uuid.UUID]:
    """Clientes (de `customer_ids`) que recibieron una plantilla de marketing en los últimos `dias`, sea de un aviso de
    pack o de otro origen: el envío a un segmento los deja fuera por `promocion_reciente`."""
    if not customer_ids:
        return set()
    nombres = select(MessageTemplate.name).where(
        MessageTemplate.tenant_id == tenant_id, func.upper(MessageTemplate.category) == CATEGORIA_MARKETING
    )
    filas = await session.execute(
        select(Conversation.customer_id)
        .join(Message, Message.conversation_id == Conversation.id)
        .where(
            Message.tenant_id == tenant_id,
            Conversation.tenant_id == tenant_id,
            Conversation.customer_id.in_(customer_ids),
            Message.direction == "outbound",
            Message.status != "failed",
            Message.created_at >= utcnow() - timedelta(days=dias),
            Message.template_name.in_(nombres),
        )
        .distinct()
    )
    return set(filas.scalars().all())
