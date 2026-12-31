"""Lo que ya gastó una conversación en LLM."""

from __future__ import annotations

import uuid

from sqlalchemy import func, select

from core.db.models import UsageLedger
from core.db.session import get_session


async def conversation_spent(conversation_id: uuid.UUID) -> float:
    """Costo acumulado de la conversación según usage_ledger (RLS lo acota)."""
    async with get_session() as session:
        total = (
            await session.execute(
                select(func.coalesce(func.sum(UsageLedger.cost_usd), 0)).where(
                    UsageLedger.conversation_id == conversation_id
                )
            )
        ).scalar()
        return float(total or 0)
