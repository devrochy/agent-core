"""Cómo se muestra al negocio la persona que hizo algo (auditorías, pedidos)."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import select

from core.db.models import Admin
from core.security.roles import ROLES_DE_PLATAFORMA

SOPORTE = "Soporte de la plataforma"


async def nombres_de_personas(session: Any, ids: Iterable[uuid.UUID | None]) -> dict[uuid.UUID, str]:
    """`{cuenta: nombre o correo}` en una sola consulta. Una cuenta de plataforma no deja su nombre ni su correo a la vista.

    `admins` no tiene negocio: pasa solo ids leídos de filas del negocio en curso, nunca los que manda un cliente."""
    buscados = {i for i in ids if i is not None}
    if not buscados:
        return {}
    filas = await session.execute(select(Admin.id, Admin.nombre, Admin.email, Admin.role).where(Admin.id.in_(buscados)))
    return {i: SOPORTE if rol in ROLES_DE_PLATAFORMA else (nombre or "").strip() or correo for i, nombre, correo, rol in filas.all()}
