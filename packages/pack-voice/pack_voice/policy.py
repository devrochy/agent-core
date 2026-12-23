"""Política de respuestas por voz del pack (ADR-0197).

La decisión final es una función PURA sobre los datos del turno. La parte
asíncrona solo lee la configuración y el estado de la conversación; así la
regla se puede probar sin base de datos ni Redis.
"""

from __future__ import annotations

import random
import re
import uuid

from sqlalchemy import select

from core.db.models import ChannelConnection, Conversation, Message
from core.db.session import get_session
from core.mcp.types import VoicePlan
from core.plugin_manager import plugin_manager
from core.shared.logger import get_logger

from .config import VoiceConfig

log = get_logger(__name__)

PLUGIN_ID = "pack_voice"

# De un audio no se copia un enlace, un correo ni una cuenta, teléfono o código: esos van también por escrito.
_NECESITA_TEXTO = re.compile(r"https?://|www\.|\S@\S|\d(?:[ -]?\d){5,}")


def decidir_por_reglas(
    config: VoiceConfig,
    *,
    texto: str,
    es_audio_entrante: bool,
    voz_anterior: bool,
    azar: int,
) -> bool:
    """Veredicto puro: ¿este turno va con nota de voz?"""
    if config.respuesta == "solo_texto":
        return False
    if not texto.strip() or len(texto) > config.max_caracteres:
        return False
    if config.solo_si_cliente_manda_audio and not es_audio_entrante:
        return False
    if config.evitar_voz_seguida and voz_anterior:
        return False
    if config.modo == "siempre":
        return True
    return 1 <= azar <= config.probabilidad_voz


async def cargar_config() -> VoiceConfig | None:
    try:
        config = await plugin_manager.load_config(PLUGIN_ID)
    except Exception:
        # Sin fila de configuración (pack instalado pero no configurado) no hay voz.
        return None
    return config if isinstance(config, VoiceConfig) else None


async def _estado_de_la_conversacion(
    conversation_id: uuid.UUID,
) -> tuple[bool, bool, bool] | None:
    """(la conexión manda voz, el cliente mandó audio en este grupo de mensajes, última respuesta fue voz).
    `None` si la conversación no tiene una conexión viva cuyo tipo declare la capacidad `voz`, o si ese tipo solo contesta con voz a un audio y no lo hubo (sin atarse a un proveedor: QR, Telegram y los que
    la sumen después)."""
    from core.gateway.connection_types import capacidades_de

    async with get_session() as session:
        conversation = await session.get(Conversation, conversation_id)
        if conversation is None or conversation.connection_id is None:
            return None
        connection = (
            await session.execute(
                select(ChannelConnection).where(
                    ChannelConnection.id == conversation.connection_id,
                    ChannelConnection.tenant_id == conversation.tenant_id,
                    ChannelConnection.deleted_at.is_(None),
                    ChannelConnection.active.is_(True),
                )
            )
        ).scalar_one_or_none()
        if connection is None:
            return None
        capacidades = capacidades_de(conversation.channel, connection.provider)
        if not capacidades.voz:
            return None

        ultimo_out = (
            await session.execute(
                select(Message)
                .where(
                    Message.tenant_id == conversation.tenant_id,
                    Message.conversation_id == conversation_id,
                    Message.direction == "outbound",
                    Message.deleted_at.is_(None),
                )
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        voz_anterior = bool(
            ultimo_out is not None
            and str(ultimo_out.media_type or "") in ("audio/ogg", "audio/tts")
        )

        entrantes = select(Message.media_type).where(
            Message.tenant_id == conversation.tenant_id,
            Message.conversation_id == conversation_id,
            Message.direction == "inbound",
            Message.deleted_at.is_(None),
        )
        ultimo_in = (
            await session.execute(
                entrantes.order_by(Message.created_at.desc(), Message.id.desc()).limit(1)
            )
        ).scalar_one_or_none()
        es_audio = str(ultimo_in or "").startswith("audio/")
        if not es_audio:
            # Varios mensajes seguidos se contestan juntos: basta un audio desde la última respuesta, aunque el
            # último sea texto. El último se mira aparte porque pudo llegar mientras salía la respuesta anterior.
            del_grupo = entrantes.where(Message.media_type.like("audio/%"))
            if ultimo_out is not None:
                del_grupo = del_grupo.where(Message.created_at > ultimo_out.created_at)
            es_audio = (await session.execute(del_grupo.limit(1))).scalar_one_or_none() is not None
    if capacidades.voz_solo_a_audio and not es_audio:
        return None
    return True, es_audio, voz_anterior


async def decidir(conversation_id: uuid.UUID, texto: str) -> VoicePlan | None:
    config = await cargar_config()
    if config is None or config.respuesta == "solo_texto":
        return None
    try:
        estado = await _estado_de_la_conversacion(conversation_id)
    except Exception:
        log.warning("voice_policy_state_failed", conversation_id=str(conversation_id), exc_info=True)
        return None
    if estado is None:
        return None
    _con_voz, es_audio, voz_anterior = estado
    if not decidir_por_reglas(
        config,
        texto=texto,
        es_audio_entrante=es_audio,
        voz_anterior=voz_anterior,
        azar=random.randint(1, 100),
    ):
        return None
    return VoicePlan(include_text=config.respuesta == "texto_y_voz" or bool(_NECESITA_TEXTO.search(texto)))


__all__ = ["PLUGIN_ID", "cargar_config", "decidir", "decidir_por_reglas"]
