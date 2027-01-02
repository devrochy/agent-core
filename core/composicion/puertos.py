"""Cumple `core.shared.puertos` con las piezas de cada capa. Importa al llamar: solo se carga lo que se usa."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.db.models import Conversation
    from core.mcp.types import BaseSkill
    from core.media.meta_media import DownloadedMedia
    from core.shared.recifrado import Conteo


class PuertosDelCore:
    async def packs_del_agente(self, tenant_id: uuid.UUID, agent_id: uuid.UUID) -> list[str]:
        from core.agents.instalaciones_agente import instaladas_en_agente

        return await instaladas_en_agente(tenant_id, agent_id)

    async def config_del_agente(
        self, tenant_id: uuid.UUID, agent_id: uuid.UUID, pack_id: str
    ) -> dict[str, object] | None:
        from core.agents.instalaciones_agente import config_del_agente

        return await config_del_agente(tenant_id, agent_id, pack_id)

    async def escalar(self, conversation_id: uuid.UUID, *, reason: str, summary: str) -> None:
        from core.orchestrator.escalation import escalate

        await escalate(conversation_id, reason=reason, summary=summary)

    def suscribir_avisos(self, module: Any, host: Any) -> None:
        from core.composicion.avisos_de_pack import suscribir_avisos

        suscribir_avisos(module, host)

    async def credenciales(
        self, connection_id: uuid.UUID | None, meta_connection_id: uuid.UUID | None, tenant_id: uuid.UUID
    ) -> tuple[str, dict[str, str]]:
        from core.gateway.sender import resolve_credentials

        return await resolve_credentials(connection_id, meta_connection_id, tenant_id)

    async def media_de_telegram(self, file_id: str, bot_token: str, *, mime_esperado: str) -> DownloadedMedia:
        from core.gateway.telegram.media import descargar_media_telegram

        return await descargar_media_telegram(file_id, bot_token, mime_esperado=mime_esperado)

    async def recifrar_tokens(self, tenant_id: uuid.UUID, *, aplicar: bool) -> Conteo:
        from core.gateway.meta_token_store import recifrar_tokens

        return await recifrar_tokens(tenant_id, aplicar=aplicar)

    async def olvidar_negocio_purgado(self, tenant_id: uuid.UUID) -> None:
        from core.referrals.purga import olvidar_negocio_purgado

        await olvidar_negocio_purgado(tenant_id)

    async def conversacion_para_aviso(self, customer_id: uuid.UUID, evento: str) -> Conversation | None:
        from core.composicion.core_handlers import destino_del_aviso

        return (await destino_del_aviso(customer_id, evento))[0]

    def skill_del_core(self) -> BaseSkill:
        from core.composicion.core_skill import CoreSkill

        return CoreSkill()
