"""Lo que el core le cumple a los packs a través del SDK (`agentcore_sdk.plataforma`, ADR-0238).

`core/__init__.py` deja conectada esta plataforma; se importa en el primer uso. Cada método delega en la pieza del
core que ya lo hacía.
"""

from __future__ import annotations

import re
import uuid
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from agentcore_contracts import Procedure
from agentcore_sdk.modulo import AgentTypeManifest, BaseModule
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from core.agents import instalaciones_agente, tipos_de_agente
from core.db.models import AppSettings
from core.db.session import get_session
from core.events.outbox import emit_domain
from core.kernel.procedures import de_pack
from core.shared import tiempo_negocio
from core.shared.logger import get_logger
from core.shared.tenant import exigir_tenant_scope, get_current_tenant_id, tenant_scope
from core.tasks import cron_negocio

log = get_logger(__name__)


class PlataformaDelCore:
    def sesion(self) -> AbstractAsyncContextManager[AsyncSession]:
        return get_session()

    def negocio_actual(self) -> uuid.UUID | None:
        return get_current_tenant_id()

    def en_negocio(self, tenant_id: uuid.UUID) -> AbstractAsyncContextManager[None]:
        return tenant_scope(tenant_id)

    async def zona_del_negocio(self, tenant_id: uuid.UUID | None) -> ZoneInfo:
        return await tiempo_negocio.zona_del_negocio(tenant_id)

    async def moneda_del_negocio(self, session: AsyncSession, tenant_id: uuid.UUID) -> str:
        moneda = (
            await session.execute(
                select(AppSettings.currency).where(
                    AppSettings.tenant_id == tenant_id, AppSettings.deleted_at.is_(None)
                )
            )
        ).scalar_one_or_none()
        # Una moneda mal escrita en la configuración no puede romper el alta (restricción ISO de las tablas).
        moneda = str(moneda or "").strip().upper()
        return moneda if re.fullmatch(r"[A-Z]{3}", moneda) else "COP"

    async def negocios_con_pack(self, pack_id: str) -> list[uuid.UUID]:
        async with get_session() as session:
            filas = (await session.execute(text("select id from tenants where deleted_at is null"))).scalars().all()
        salida: list[uuid.UUID] = []
        for fila in filas:
            tenant_id = uuid.UUID(str(fila))
            try:
                async with tenant_scope(tenant_id):
                    if pack_id in await instalaciones_agente.packs_del_negocio(tenant_id):
                        salida.append(tenant_id)
            except Exception:
                log.warning("packs_del_negocio_ilegibles", pack=pack_id, tenant_id=str(tenant_id), exc_info=True)
        return salida

    async def emitir_evento(
        self, session: AsyncSession, *, tenant_id: uuid.UUID, topic: str, dedupe_key: str, payload: dict[str, Any]
    ) -> bool:
        return await emit_domain(session, tenant_id=tenant_id, topic=topic, dedupe_key=dedupe_key, payload=payload)

    async def debe_correr(self, tenant_id: uuid.UUID, tarea: str, *, ahora: datetime) -> bool:
        # Con otro negocio en contexto la RLS no devuelve nada y una tarea que el negocio apagó figuraría encendida.
        exigir_tenant_scope(tenant_id, "debe_correr")
        return await cron_negocio.debe_correr(tenant_id, tarea, ahora=ahora)

    async def registrar_corrida(self, tenant_id: uuid.UUID, tarea: str, *, acciones: int, resumen: str) -> None:
        await cron_negocio.registrar(tenant_id, tarea, acciones=acciones, resumen=resumen)

    async def registrar_fallo(self, tenant_id: uuid.UUID, tarea: str, *, error_class: str) -> None:
        await cron_negocio.registrar_fallo(tenant_id, tarea, error_class=error_class)

    def procedimientos_de(self, pack_id: str) -> list[Procedure]:
        return de_pack.cargar(pack_id)

    def tipo_de_agente(self, modulo: BaseModule) -> AgentTypeManifest | None:
        return tipos_de_agente.manifiesto_del_modulo(modulo)
