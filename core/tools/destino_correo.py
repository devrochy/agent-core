"""A quién puede escribir `send_email`: solo a una dirección que es del cliente de la conversación.

`to` lo arma el LLM. Sin este filtro, un cliente (o un texto inyectado) podía hacer que el negocio enviara un correo,
con asunto y cuerpo elegidos, a cualquier dirección desde la cuenta SMTP del negocio, y que el mensaje cayera en la
conversación de otro cliente por correo (invariante 7, ADR-0071). Una dirección vale si:

- la escribió el propio cliente en un mensaje de esta conversación, o
- está en su perfil (`email`, `correo`…) o es su identidad en el canal de correo.

Sin conversación o sin cliente no hay forma de comprobarlo: no se envía (fail-closed).
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy import select

from core.db.models import Customer, Message
from core.db.session import get_session
from core.shared.tenant import get_current_tenant_id

# Mensajes del cliente que se revisan: lo reciente basta y acota la consulta.
_MENSAJES_REVISADOS = 100
_CLAVES_DE_CORREO = ("email", "correo", "e-mail", "mail", "email_cliente")
_CORREO_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")


def correos_en(texto: Any) -> set[str]:
    """Las direcciones que aparecen en un texto, en minúsculas y sin el punto final de una frase."""
    if not isinstance(texto, str):
        return set()
    return {m.group(0).rstrip(".").lower() for m in _CORREO_RE.finditer(texto)}


def _correos_del_perfil(cliente: Customer) -> set[str]:
    encontrados: set[str] = set()
    if cliente.channel == "email":
        encontrados |= correos_en(cliente.external_id)
    atributos = cliente.attributes if isinstance(cliente.attributes, dict) else {}
    for clave, valor in atributos.items():
        if str(clave).lower() in _CLAVES_DE_CORREO:
            encontrados |= correos_en(valor)
    return encontrados


async def correo_es_del_cliente(
    destino: str, customer_id: uuid.UUID | None, conversation_id: uuid.UUID | None
) -> bool:
    """True si `destino` (ya normalizado a una sola dirección) es del cliente de esta conversación."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None or customer_id is None or conversation_id is None:
        return False
    objetivo = destino.strip().lower()
    async with get_session() as session:
        cliente = (
            await session.execute(
                select(Customer).where(
                    Customer.id == customer_id,
                    Customer.tenant_id == tenant_id,
                    Customer.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if cliente is None:
            return False
        if objetivo in _correos_del_perfil(cliente):
            return True
        contenidos = (
            await session.execute(
                select(Message.content)
                .where(
                    Message.tenant_id == tenant_id,
                    Message.conversation_id == conversation_id,
                    Message.direction == "inbound",
                    Message.deleted_at.is_(None),
                )
                .order_by(Message.created_at.desc())
                .limit(_MENSAJES_REVISADOS)
            )
        ).scalars().all()
    return any(objetivo in correos_en(c) for c in contenidos)
