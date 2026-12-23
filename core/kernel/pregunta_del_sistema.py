"""La pregunta de una acción la hace el sistema, no el modelo (segunda adenda 2026-12-22 de ADR-0050).

Solo para tools que definen `MCPTool.pregunta` y fuera del gobierno del motor de procedimientos:

- `elegida`: el cliente contestó con una opción de lo que el servidor le acababa de ofrecer («el primer horario»). La tool
  dice qué argumentos son, el pendiente queda abierto y el turno sale con la pregunta del servidor, sin pasar por el modelo.
- `redactada`: el modelo sí llamó la acción y quedó esperando: se manda esa misma pregunta en vez de la suya.
- `aceptada`: el cliente contestó «sí» a secas a esa pregunta: la acción se llama con los argumentos que se preguntaron. Se
  vuelve a redactar antes: si ya no dice lo mismo (cambió la lista, se retiró el inmueble), no se da por aceptada.

La compuerta sigue siendo `confirmacion_pendiente.resolver_llamada`: aquí no se ejecuta nada. Ante cualquier duda o error
devuelve None y el turno sigue con el modelo, como siempre.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import Conversation
from core.db.session import get_owned, get_session
from core.kernel import confirmacion_pendiente as pendientes
from core.mcp.types import MCPTool, ToolContext
from core.shared.logger import get_logger

log = get_logger(__name__)

_TIMEOUT_S = 5


@dataclass(frozen=True)
class Aceptada:
    tool: str
    argumentos: dict[str, Any]
    mensaje_id: uuid.UUID  # el «sí» del cliente


def _con_pregunta(tools: Collection[MCPTool]) -> list[MCPTool]:
    # Lo irreversible se sigue preguntando como siempre (misma regla que `ya_preguntada`).
    return [t for t in tools if t.pregunta is not None and t.sensible and t.side_effect == "write"]


async def _redactar(tool: MCPTool, argumentos: Mapping[str, Any], contexto: ToolContext) -> str | None:
    assert tool.pregunta is not None
    return (await tool.pregunta.redactar(dict(argumentos), contexto) or "").strip() or None


async def _conversacion(session: AsyncSession, contexto: ToolContext, tenant_id: uuid.UUID) -> Conversation | None:
    return (
        await session.execute(
            select(Conversation)
            .where(Conversation.id == contexto.conversation_id, Conversation.tenant_id == tenant_id)
            .with_for_update()
        )
    ).scalar_one_or_none()


async def elegida(tenant_id: uuid.UUID, tools: Collection[MCPTool], contexto: ToolContext) -> str | None:
    """La pregunta que hay que mandarle al cliente porque acaba de elegir, con el pendiente ya abierto; o None."""
    candidatas = _con_pregunta(tools)
    if not candidatas:
        return None
    try:
        async with asyncio.timeout(_TIMEOUT_S):
            async with get_session() as session:
                intercambio = await pendientes.ultimo_intercambio(session, tenant_id, contexto.conversation_id)
            if intercambio is None:
                return None
            opciones: list[tuple[MCPTool, dict[str, Any]]] = []
            for tool in candidatas:
                assert tool.pregunta is not None
                args = await tool.pregunta.elegir(contexto, intercambio.respuesta, intercambio.pregunta)
                if args is not None:
                    opciones.append((tool, args))
            if len(opciones) != 1:
                return None
            tool, argumentos = opciones[0]
            texto = await _redactar(tool, argumentos, contexto)
        if texto is None:
            return None
        async with get_session() as session:
            conversacion = await _conversacion(session, contexto, tenant_id)
            if conversacion is None:
                return None
            entrantes = await pendientes.leer_entrantes(session, tenant_id, contexto.conversation_id)
            estado = dict(conversacion.state)
            # Entró otro mensaje, o lo que contesta es la pregunta de otra acción.
            if entrantes.ultimo != intercambio.mensaje_id or pendientes.vigente(
                estado.get(pendientes.CLAVE), entrantes
            ):
                return None
            conversacion.state = {
                **estado,
                pendientes.CLAVE: {
                    "tool": tool.name, "arguments": argumentos, "inbound_id": str(entrantes.ultimo), "pregunta": texto,
                },
            }
        log.info("pregunta_del_sistema_por_eleccion", tool=tool.name)
        return texto
    except Exception as exc:
        log.warning("pregunta_del_sistema_eleccion_fallo", error=type(exc).__name__)
        return None


async def redactada(tenant_id: uuid.UUID, tools: Collection[MCPTool], contexto: ToolContext) -> str | None:
    """La pregunta del pendiente que el modelo abrió en este turno, si su tool la redacta; o None."""
    por_nombre = {t.name: t for t in _con_pregunta(tools)}
    if not por_nombre:
        return None
    try:
        async with get_session() as session:
            conversacion = await get_owned(session, Conversation, contexto.conversation_id, tenant_id)
            pendiente = conversacion.state.get(pendientes.CLAVE) if conversacion is not None else None
            entrantes = await pendientes.leer_entrantes(session, tenant_id, contexto.conversation_id)
        if not isinstance(pendiente, Mapping):
            return None
        tool = por_nombre.get(str(pendiente.get("tool")))
        if tool is None or pendiente.get("inbound_id") != str(entrantes.ultimo):  # uno viejo no es de este turno
            return None
        async with asyncio.timeout(_TIMEOUT_S):
            texto = await _redactar(tool, pendiente["arguments"], contexto)
        if texto is None:
            return None
        async with get_session() as session:
            conversacion = await _conversacion(session, contexto, tenant_id)
            if conversacion is None or conversacion.state.get(pendientes.CLAVE) != pendiente:
                return None
            conversacion.state = {**conversacion.state, pendientes.CLAVE: {**pendiente, "pregunta": texto}}
        return texto
    except Exception as exc:
        log.warning("pregunta_del_sistema_redactar_fallo", error=type(exc).__name__)
        return None


async def _sigue_igual(tool: MCPTool, pendiente: Mapping[str, Any], contexto: ToolContext) -> bool:
    """¿La pregunta que leyó el cliente todavía dice lo mismo? Si no se puede comprobar, no."""
    try:
        async with asyncio.timeout(_TIMEOUT_S):
            return await _redactar(tool, pendiente["arguments"], contexto) == pendiente["pregunta"]
    except Exception as exc:
        log.warning("pregunta_del_sistema_comprobar_fallo", error=type(exc).__name__)
        return False


async def _descartar(tenant_id: uuid.UUID, contexto: ToolContext, pendiente: Mapping[str, Any]) -> None:
    """Quita el pendiente: sus argumentos ya son otra cosa, y el modelo podría repetirlos y ejecutarlos sin preguntar."""
    async with get_session() as session:
        conversacion = await _conversacion(session, contexto, tenant_id)
        if conversacion is not None and conversacion.state.get(pendientes.CLAVE) == pendiente:
            conversacion.state = {k: v for k, v in conversacion.state.items() if k != pendientes.CLAVE}


async def aceptada(tenant_id: uuid.UUID, tools: Collection[MCPTool], contexto: ToolContext) -> Aceptada | None:
    """La acción que el cliente acaba de aceptar con un «sí» a secas a la pregunta del sistema, o None."""
    from core.kernel.procedures.clasificador import es_si_directo

    por_nombre = {t.name: t for t in _con_pregunta(tools)}
    if not por_nombre:
        return None
    try:
        async with get_session() as session:
            conversacion = await get_owned(session, Conversation, contexto.conversation_id, tenant_id)
            pendiente = conversacion.state.get(pendientes.CLAVE) if conversacion is not None else None
            if not isinstance(pendiente, Mapping) or not pendiente.get("pregunta"):
                return None
            entrantes = await pendientes.leer_entrantes(session, tenant_id, contexto.conversation_id)
            intercambio = await pendientes.ultimo_intercambio(session, tenant_id, contexto.conversation_id)
        tool = por_nombre.get(str(pendiente.get("tool")))
        if tool is None or not pendientes.vigente(pendiente, entrantes):
            return None
        # Se comprueba con cualquier respuesta, no solo con el «sí» a secas: a las demás las lee el modelo.
        if not await _sigue_igual(tool, pendiente, contexto):
            log.info("pregunta_del_sistema_cambio", tool=tool.name)
            await _descartar(tenant_id, contexto, pendiente)
            return None
        if (
            intercambio is None
            or not es_si_directo(intercambio.respuesta)
            # Lo último que leyó el cliente es la pregunta: un aviso posterior deja el «sí» sin destinatario claro.
            or not " ".join(intercambio.pregunta.split()).endswith(" ".join(str(pendiente["pregunta"]).split()))
        ):
            return None
        return Aceptada(tool.name, dict(pendiente["arguments"]), intercambio.mensaje_id)
    except Exception as exc:
        log.warning("pregunta_del_sistema_aceptar_fallo", error=type(exc).__name__)
        return None
