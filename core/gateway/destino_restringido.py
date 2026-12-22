"""A qué conversación sale un aviso cuyo destino es la conexión restringida de un agente (ADR-0233).

Falla cerrado: sin una conversación que cumpla TODO, no hay destino (nunca se cae a «la de WhatsApp más reciente»).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select, text

from core.db.models import AuditLog, ChannelConnection, Conversation, Customer
from core.db.session import get_session
from core.gateway.acceso import ACCESO_RESTRINGIDO, esta_autorizado

CANALES = ("whatsapp", "telegram")
ACCION_SIN_DESTINO = "aviso_sin_destino"

# Motivos (conjunto cerrado).
CLIENTE_INEXISTENTE = "cliente_inexistente"
SIN_CONVERSACION = "sin_conversacion_restringida"
NO_AUTORIZADO = "contacto_no_autorizado"
AGENTE_PAUSADO = "agente_pausado"


@dataclass(frozen=True)
class Destino:
    conversacion: Conversation | None
    motivo: str = ""


async def destino_de(tenant_id: uuid.UUID, customer_id: uuid.UUID, agent_id: uuid.UUID) -> Destino:
    """La conversación más reciente del cliente en una conexión restringida y viva cuya release vigente (activa o
    canary) lleva ese agente, con el contacto todavía autorizado y el agente sin pausa."""
    async with get_session() as session:
        cliente = await session.get(Customer, customer_id)
        if cliente is None or cliente.tenant_id != tenant_id:
            return Destino(None, CLIENTE_INEXISTENTE)
        pausa = (
            await session.execute(
                text("SELECT paused_at FROM agents WHERE tenant_id = :t AND id = :a"),
                {"t": tenant_id, "a": agent_id},
            )
        ).first()
        if pausa is not None and pausa[0] is not None:
            return Destino(None, AGENTE_PAUSADO)
        conexiones = (
            await session.execute(
                text(
                    "SELECT DISTINCT cc.id FROM channel_connections cc "
                    "JOIN release_components rc ON rc.tenant_id = cc.tenant_id AND rc.connection_id = cc.id "
                    "AND rc.release_id IN (cc.active_release_id, cc.canary_release_id) "
                    "WHERE cc.tenant_id = :t AND cc.deleted_at IS NULL AND cc.acceso = :acceso AND rc.agent_id = :a"
                ),
                {"t": tenant_id, "acceso": ACCESO_RESTRINGIDO, "a": agent_id},
            )
        ).scalars().all()
        if not conexiones:
            return Destino(None, SIN_CONVERSACION)
        conversaciones = (
            await session.execute(
                select(Conversation)
                .join(ChannelConnection, ChannelConnection.id == Conversation.connection_id)
                .where(
                    Conversation.tenant_id == tenant_id,
                    Conversation.customer_id == customer_id,
                    Conversation.connection_id.in_(conexiones),
                    Conversation.channel.in_(CANALES),
                    Conversation.deleted_at.is_(None),
                )
                .order_by(Conversation.started_at.desc())
            )
        ).scalars().all()
        for conversacion in conversaciones:
            if await esta_autorizado(
                session, tenant_id, conversacion.connection_id, conversacion.channel, cliente.external_id
            ):
                return Destino(conversacion)
    return Destino(None, NO_AUTORIZADO if conversaciones else SIN_CONVERSACION)


async def registrar_sin_destino(tenant_id: uuid.UUID, evento: str, notice_key: str, motivo: str) -> None:
    """Deja constancia de un aviso que no tenía a dónde salir."""
    async with get_session() as session:
        session.add(
            AuditLog(
                tenant_id=tenant_id,
                actor="core:avisos",
                action=ACCION_SIN_DESTINO,
                input={"evento": evento, "aviso": notice_key, "motivo": motivo},
            )
        )
