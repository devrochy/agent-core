"""Última ubicación que el cliente compartió en la conversación (HU-INMO-02, ADR-0165 §1).

La acción que necesita el pin («cerca de mí», captación con pin) lo lee con `ultima_ubicacion(context)`: así el
LLM nunca copia coordenadas. La conversación sale del `ToolContext` (no de un argumento), y solo cuenta un mensaje
ENTRANTE del episodio en curso y de las últimas 24 h: un pin de hace dos días, o de otra conversación, no se usa.

Es dato no confiable: el cliente puso el nombre y la dirección, y las coordenadas son las que su teléfono mandó. Quien
lo use lo trata como candidato a confirmar, nunca como un hecho verificado.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text

from core.db.session import get_session
from core.mcp.types import ToolContext
from core.shared.tenant import get_current_tenant_id

VENTANA_HORAS = 24


@dataclass(frozen=True)
class Ubicacion:
    lat: float
    lng: float
    nombre: str
    direccion: str
    recibida_en: datetime


async def ultima_ubicacion(context: ToolContext) -> Ubicacion | None:
    """El pin más reciente del cliente en esta conversación, o None si no hay uno vigente."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        return None
    async with get_session() as session:
        fila = (
            await session.execute(
                text(
                    "SELECT m.ubicacion, m.created_at FROM messages m "
                    "JOIN conversations c ON c.tenant_id = m.tenant_id AND c.id = m.conversation_id "
                    "WHERE m.tenant_id = :t AND m.conversation_id = :c AND m.deleted_at IS NULL "
                    "AND m.direction = 'inbound' AND m.ubicacion IS NOT NULL "
                    "AND m.created_at >= now() - make_interval(hours => :h) "
                    "AND m.created_at >= coalesce(c.episode_started_at, '-infinity'::timestamptz) "
                    "ORDER BY m.created_at DESC, m.id DESC LIMIT 1"
                ),
                {"t": tenant_id, "c": context.conversation_id, "h": VENTANA_HORAS},
            )
        ).first()
    if fila is None:
        return None
    dato, recibida_en = fila
    try:
        return Ubicacion(
            lat=float(dato["lat"]),
            lng=float(dato["lng"]),
            nombre=str(dato.get("nombre") or ""),
            direccion=str(dato.get("direccion") or ""),
            recibida_en=recibida_en,
        )
    except (KeyError, TypeError, ValueError):
        return None
