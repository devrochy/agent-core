"""Handler genérico de los avisos por evento que declaran los packs (HU-INMO-04, ADR-0157).

`plugin_manager.activate` llama a `suscribir_avisos(module, host)` dentro de la activación del pack: registra sus
avisos y los suscribe con `host.subscribe`, así `mcp_host.remove_plugin` los limpia en los tres sitios (desactivar,
fallo de activación y fork del worker). Los avisos de pack se emiten solo por el outbox (ADR-0107).

El negocio sale de `get_current_tenant_id()` (el `tenant_scope` del despachador), nunca del payload. El payload es
dato validado por el esquema del aviso (invariante 7). El envío es el de ADR-0108 (`send_event_notice`): ventana,
plantilla mapeada, `sin_plantilla` e idempotencia por `notice_key`.
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import ValidationError

from core.gateway.aviso_registry import (
    CATEGORIA_MARKETING,
    DESTINO_RESTRINGIDO_DEL_AGENTE,
    AvisoDeclarado,
    AvisoInvalido,
    aviso_registry,
    campos_de_clave,
)
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id

log = get_logger(__name__)


def suscribir_avisos(module: Any, host: Any) -> None:
    """Registra y suscribe los `declared_avisos` del pack. Llamar dentro de `begin_activation`/`end_activation`.
    Un aviso mal declarado lanza `AvisoInvalido` y el pack no se activa."""
    from core.releases.packs import es_de_plataforma

    avisos: list[AvisoDeclarado] = list(getattr(module, "declared_avisos", None) or [])
    if not avisos:
        return
    plugin_id = str(module.id)
    if not es_de_plataforma(module):
        raise AvisoInvalido(plugin_id, "solo las habilidades de la plataforma declaran avisos")
    aviso_registry.registrar(plugin_id, avisos, module.config_schema)
    for aviso in avisos:
        host.subscribe(aviso.evento, _handler_de(aviso.evento))


def _handler_de(evento: str):
    async def handler(**payload: Any) -> None:
        await avisar(evento, payload)

    handler.__name__ = f"aviso_de_pack__{evento.replace('.', '_')}"
    return handler


async def _texto_de_respaldo(plugin_id: str, campo: str, esquema_config: Any) -> str:
    """Texto por defecto del aviso: el de la config del negocio o, sin fila de config, el del esquema. Nunca lanza:
    el outbox reintentaría cinco veces por un texto."""
    from core.plugin_manager import plugin_manager

    try:
        config = await plugin_manager.load_config(plugin_id)
        valor = getattr(config, campo, None) if config is not None else None
    except Exception:
        log.warning("aviso_de_pack_config_ilegible", plugin_id=plugin_id)
        valor = None
    if not isinstance(valor, str):
        info = (getattr(esquema_config, "model_fields", {}) or {}).get(campo)
        valor = info.default if info is not None and isinstance(info.default, str) else ""
    return valor


async def _tope_semanal(plugin_id: str, campo: str, esquema_config: Any) -> int:
    """Tope de plantillas de marketing por cliente en 7 días: el de la config del negocio, el del esquema o el del core.
    Nunca lanza ni baja de 1."""
    from core.marketing import TOPE_SEMANAL_POR_DEFECTO
    from core.plugin_manager import plugin_manager

    if not campo:
        return TOPE_SEMANAL_POR_DEFECTO
    try:
        config = await plugin_manager.load_config(plugin_id)
        valor = getattr(config, campo, None) if config is not None else None
    except Exception:
        log.warning("aviso_de_pack_config_ilegible", plugin_id=plugin_id)
        valor = None
    if not isinstance(valor, int) or isinstance(valor, bool):
        info = (getattr(esquema_config, "model_fields", {}) or {}).get(campo)
        valor = info.default if info is not None and isinstance(info.default, int) else TOPE_SEMANAL_POR_DEFECTO
    return max(int(valor), 1)


async def _diferir_a_la_apertura(
    evento: str, payload: dict[str, Any], notice_key: str, apertura_iso: str, tenant_id: uuid.UUID
) -> None:
    """Vuelve a emitir el mismo evento al outbox con `entregar_desde` = apertura del horario legal de contacto
    (`core.horario_contacto`). El evento original termina entregado; el nuevo se evalúa de cero al abrir (consentimiento,
    tope y pausas con el estado de ese momento). La `dedupe_key` incluye la apertura: una entrega repetida del original
    no duplica el diferido, y al abrir el aviso ya está dentro de la ventana, así que no vuelve a diferirse."""
    from datetime import datetime

    from core.db.session import get_session
    from core.events.outbox import emit_domain

    apertura = datetime.fromisoformat(apertura_iso)
    async with get_session() as session:
        await emit_domain(
            session,
            tenant_id=tenant_id,
            topic=evento,
            dedupe_key=f"{notice_key}:horario:{apertura_iso}",
            payload=payload,
            entregar_desde=apertura,
        )


async def avisar(evento: str, payload: dict[str, Any]) -> None:
    """Avisa al cliente de un evento de pack: plantilla o texto según la ventana (ADR-0108)."""
    from core.agents.instalaciones_agente import packs_del_negocio
    from core.events.core_handlers import _whatsapp_conversation_for
    from core.gateway import destino_restringido
    from core.gateway.event_notices import FUERA_DE_HORARIO, clean_param, send_event_notice
    from core.plugin_manager import plugin_manager

    registrado = aviso_registry.get(evento)
    if registrado is None:
        log.warning("aviso_de_pack_no_registrado", evento=evento)
        return
    plugin_id, aviso = registrado
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("aviso de pack fuera del tenant_scope de su negocio")
    tenant_id = uuid.UUID(str(tenant_id))
    habilitados = await packs_del_negocio(tenant_id, con_core=False) - await plugin_manager.disabled_plugins_for_tenant(
        tenant_id
    )
    if plugin_id not in habilitados:
        log.info("aviso_de_pack_pack_no_habilitado", evento=evento, plugin_id=plugin_id)
        return
    try:
        datos = aviso.esquema.model_validate(payload)
    except ValidationError:
        # Un payload que no cumple el esquema no mejora con reintentos.
        log.warning("aviso_de_pack_payload_invalido", evento=evento)
        return
    valores = datos.model_dump(mode="json")
    partes = {c: valores.get(c) for c in campos_de_clave(aviso.clave_idempotencia)}
    if any(v is None or str(v).strip() == "" for v in partes.values()):
        # Con una clave vacía `evento:None` deduplicaría todos los avisos del evento para siempre.
        log.warning("aviso_de_pack_clave_vacia", evento=evento)
        return
    notice_key = f"{evento}:{aviso.clave_idempotencia.format(**{k: str(v) for k, v in partes.items()})}"

    customer_id = uuid.UUID(valores["customer_id"])
    restringido = aviso.destino == DESTINO_RESTRINGIDO_DEL_AGENTE
    if restringido:
        destino = await destino_restringido.destino_de(tenant_id, customer_id, uuid.UUID(valores["agent_id"]))
        conversation = destino.conversacion
        if conversation is None:
            await destino_restringido.registrar_sin_destino(tenant_id, evento, notice_key, destino.motivo)
    else:
        conversation = await _whatsapp_conversation_for(customer_id)
    if conversation is None:
        log.info("event_notice_sin_conversacion", topic=evento, customer_id=str(customer_id))
        return
    from core.db.models import Customer
    from core.db.session import get_session

    async with get_session() as session:
        customer = await session.get(Customer, customer_id)
    if customer is not None and customer.tenant_id != tenant_id:
        customer = None  # segundo cinturón además de RLS
    # `customer.name` lo puede escribir el LLM: el core lo limpia y pisa cualquier `cliente` del payload.
    contexto = {k: v for k, v in valores.items() if k != "customer_id"}
    contexto["cliente"] = {"nombre": clean_param((customer.name if customer else None) or "", 60) or "cliente"}
    esquema_config = plugin_manager._require(plugin_id).config_schema
    texto = await _texto_de_respaldo(plugin_id, aviso.texto_respaldo, esquema_config)
    marketing = aviso.categoria == CATEGORIA_MARKETING
    result = await send_event_notice(
        conversation.id,
        evento,
        contexto,
        notice_key=notice_key,
        default_fallback_text=texto,
        texto_de_canal=texto if restringido else "",
        marketing=marketing,
        tope_semanal=await _tope_semanal(plugin_id, aviso.tope_semanal, esquema_config) if marketing else None,
    )
    if marketing and result.modo == FUERA_DE_HORARIO:
        await _diferir_a_la_apertura(evento, payload, notice_key, result.detalle, tenant_id)
    log.info(
        "event_notice_resultado",
        topic=evento,
        conversation_id=str(conversation.id),
        modo=result.modo,
        detalle=result.detalle,
    )


__all__ = ["avisar", "suscribir_avisos"]
