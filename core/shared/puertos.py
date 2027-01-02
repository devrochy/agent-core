"""Lo que la base necesita preguntar hacia arriba (ADR-0239).

La base no importa de los canales, del motor ni de la entrega. Cuando una pieza suya necesita algo de ahí (credenciales
de una conexión, escalar una conversación), lo pide por aquí. Lo cumple `core/composicion/puertos.py`, que
`core/__init__.py` deja conectado y se importa en el primer uso. Antes de sumar un método, mira si la pieza que lo
necesita está en la capa equivocada: moverla es mejor.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from core.db.models import Conversation
    from core.mcp.types import BaseSkill
    from core.media.meta_media import DownloadedMedia
    from core.shared.recifrado import Conteo


class Puertos(Protocol):
    async def packs_del_agente(self, tenant_id: uuid.UUID, agent_id: uuid.UUID) -> list[str]: ...
    async def config_del_agente(
        self, tenant_id: uuid.UUID, agent_id: uuid.UUID, pack_id: str
    ) -> dict[str, object] | None: ...
    async def escalar(self, conversation_id: uuid.UUID, *, reason: str, summary: str) -> None: ...
    def suscribir_avisos(self, module: Any, host: Any) -> None: ...
    async def credenciales(
        self, connection_id: uuid.UUID | None, meta_connection_id: uuid.UUID | None, tenant_id: uuid.UUID
    ) -> tuple[str, dict[str, str]]: ...
    async def media_de_telegram(self, file_id: str, bot_token: str, *, mime_esperado: str) -> DownloadedMedia: ...
    async def recifrar_tokens(self, tenant_id: uuid.UUID, *, aplicar: bool) -> Conteo: ...
    async def olvidar_negocio_purgado(self, tenant_id: uuid.UUID) -> None: ...
    async def conversacion_para_aviso(self, customer_id: uuid.UUID, evento: str) -> Conversation | None: ...
    def skill_del_core(self) -> BaseSkill: ...


_fabrica: Callable[[], Puertos] | None = None
_actual: Puertos | None = None


def conectar(fabrica: Callable[[], Puertos]) -> None:
    global _fabrica, _actual
    _fabrica, _actual = fabrica, None


def puertos() -> Puertos:
    global _actual
    if _actual is None:
        if _fabrica is None:
            raise RuntimeError("los puertos del core no están conectados")
        _actual = _fabrica()
    return _actual
