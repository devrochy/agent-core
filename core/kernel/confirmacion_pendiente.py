"""Confirmación de una acción con efecto fuera del gobierno del motor (HU-ARCH-36, adenda de ADR-0050).

La primera llamada no ejecuta: deja el pendiente en `conversations.state` y el modelo le pregunta
al cliente. La repetición con los mismos argumentos solo ejecuta si el cliente contestó esa pregunta:

- Hay un mensaje del cliente posterior al que abrió el pendiente: el modelo no se confirma solo, ni
  en el mismo lote, ni en otra vuelta del turno, ni en un reintento sin mensaje nuevo.
- La pregunta salió, y es la del turno inmediatamente anterior: el mensaje que abrió el pendiente es
  el último del cliente que ya tuvo respuesta. Un pendiente de hace varios turnos se vuelve a pedir.

Excepción (adenda 2026-12-22 de ADR-0050): si el modelo ya preguntó por su cuenta y el cliente contestó «sí», la primera
llamada ejecuta cuando la tool define `ya_preguntada` y reconoce en ese mensaje la misma acción con los mismos datos. Un
mensaje del cliente confirma UNA acción: su id queda en `CLAVE_USADO`.

Y si el modelo preguntó sin llamar la acción (adenda 2027-01-01 de ADR-0050), el bucle se lo avisa en ese mismo turno
(`accion_sin_llamar`). Desde ahí y hasta el final del turno las llamadas solo abren o renuevan el pendiente (`solo_abrir`):
la orden vino del sistema, así que nunca ejecuta, ni con un pendiente que ya se podía contestar.

El historial que relee el modelo es solo texto (ADR-0130): el pendiente vigente entra al bloque
dinámico para que pueda repetir los argumentos. Los rótulos viven en el playbook del kernel
`confirmacion-pendiente` (invariante 3) y cada valor se escapa como dato (invariante 7).
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from functools import cache
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import Conversation
from core.db.session import get_session
from core.kernel.procedures.textos import secciones
from core.kernel.tarjeta import RotulosInvalidos
from core.mcp.types import MCPTool
from core.shared.logger import get_logger
from core.shared.texto_seguro import MAX_VALOR_CHARS, escapar

log = get_logger(__name__)

CLAVE = "pending_confirmation"
CLAVE_USADO = "confirmation_used_by"  # id del mensaje del cliente que ya confirmó una acción
_ENTREGADO = frozenset({"sent", "delivered", "read"})
_MAX_MENSAJES = 12
_TIMEOUT_YA_PREGUNTADA_S = 5
PLAYBOOK = "confirmacion-pendiente"
CLAVES = ("confirmacion_accion", "sin_llamar", "encabezado", "aviso", "linea", "sin_argumentos")
_NOMBRE = re.compile(r"^[a-zA-Z0-9_]{1,80}$")


@dataclass(frozen=True)
class Entrantes:
    """Últimos mensajes del cliente: el más reciente y el más reciente que ya tuvo respuesta."""

    ultimo: uuid.UUID | None
    respondido: uuid.UUID | None


def parsear(contenido: str) -> dict[str, str]:
    crudas = secciones(contenido)
    faltan = [c for c in CLAVES if len(crudas.get(c, [])) != 1]
    if faltan:
        raise RotulosInvalidos(f"textos de la confirmación pendiente incompletos o con varias líneas: {faltan}")
    return {c: crudas[c][0] for c in CLAVES}


@cache
def textos() -> dict[str, str]:
    """Textos del playbook del kernel (fail-closed: si el archivo está roto, lanza)."""
    from core.shared.playbooks import load_core_playbook

    return parsear(load_core_playbook(PLAYBOOK))


def mensaje_al_modelo(accion: str) -> str:
    return textos()["confirmacion_accion"].format(accion=accion)


def accion_sin_llamar(respuesta: str, tools: Collection[MCPTool], llamadas: Collection[str]) -> str:
    """La acción por la que el modelo le pregunta al cliente sin haberla llamado en el turno, o "". Puro.

    Cada tool declara cómo se ve su pregunta (`MCPTool.pregunta_propia`). Con dos candidatas no se adivina."""
    nombres = [
        t.name
        for t in tools
        if t.sensible and t.pregunta_propia is not None and t.name not in llamadas and t.pregunta_propia.search(respuesta or "")
    ]
    return nombres[0] if len(nombres) == 1 else ""


def aviso_sin_llamar(accion: str) -> str:
    return textos()["sin_llamar"].format(accion=accion)


async def leer_entrantes(session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> Entrantes:
    fila = (
        await session.execute(
            text(
                "SELECT"
                " (SELECT id FROM messages WHERE tenant_id = :t AND conversation_id = :c AND deleted_at IS NULL"
                "  AND direction = 'inbound' ORDER BY created_at DESC, id DESC LIMIT 1) AS ultimo,"
                " (SELECT i.id FROM messages i WHERE i.tenant_id = :t AND i.conversation_id = :c"
                "  AND i.deleted_at IS NULL AND i.direction = 'inbound' AND i.created_at < ("
                "    SELECT max(o.created_at) FROM messages o WHERE o.tenant_id = :t AND o.conversation_id = :c"
                "    AND o.deleted_at IS NULL AND o.direction = 'outbound' AND o.status IS DISTINCT FROM 'failed')"
                "  ORDER BY i.created_at DESC, i.id DESC LIMIT 1) AS respondido"
            ),
            {"t": tenant_id, "c": conversation_id},
        )
    ).one()
    return Entrantes(ultimo=fila.ultimo, respondido=fila.respondido)


def vigente(pendiente: Mapping[str, Any] | None, entrantes: Entrantes) -> bool:
    """¿El último mensaje del cliente contesta la pregunta de este pendiente? Puro."""
    abierto_en = (pendiente or {}).get("inbound_id")
    if not abierto_en or entrantes.ultimo is None or entrantes.respondido is None:
        return False
    return str(entrantes.ultimo) != abierto_en and str(entrantes.respondido) == abierto_en


@dataclass(frozen=True)
class Intercambio:
    """Lo último que escribió el agente y todo lo que el cliente contestó después."""

    mensaje_id: uuid.UUID  # el último mensaje del cliente
    pregunta: str
    respuesta: str


def _texto_visible(contenido: Any, interactivo: Any) -> str:
    """El mensaje con las filas de su lista, numeradas: `content` solo guarda el cuerpo."""
    filas = interactivo.get("rows") if isinstance(interactivo, Mapping) else None
    lineas = [f"{n}. {f.get('title') or ''}" for n, f in enumerate(filas or [], start=1) if isinstance(f, Mapping)]
    return "\n".join([str(contenido or ""), *lineas])


async def ultimo_intercambio(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID
) -> Intercambio | None:
    """Un mensaje de una persona del equipo, uno que falló o uno en cola en el medio lo descartan (None): no se sabe qué
    está contestando el cliente."""
    filas = (
        await session.execute(
            text(
                "SELECT id, direction, sender_type, status, content, interactive FROM messages WHERE tenant_id = :t"
                " AND conversation_id = :c AND deleted_at IS NULL ORDER BY created_at DESC, id DESC LIMIT :n"
            ),
            {"t": tenant_id, "c": conversation_id, "n": _MAX_MENSAJES},
        )
    ).all()
    entrantes = 0
    while entrantes < len(filas) and filas[entrantes].direction == "inbound":
        entrantes += 1
    fin = entrantes
    while fin < len(filas) and filas[fin].direction == "outbound":
        fin += 1
    salientes = filas[entrantes:fin]
    if not entrantes or not salientes or fin == _MAX_MENSAJES:
        return None
    if any(f.sender_type != "agent" or f.status not in _ENTREGADO for f in salientes):
        return None
    return Intercambio(
        mensaje_id=filas[0].id,
        pregunta="\n".join(_texto_visible(f.content, f.interactive) for f in reversed(salientes)),
        respuesta=" ".join(str(f.content or "") for f in reversed(filas[:entrantes])),
    )


async def _si_a_la_pregunta(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID
) -> tuple[uuid.UUID, str] | None:
    """(id del último mensaje del cliente, lo que le había escrito el agente) si TODO lo que el cliente escribió después
    es un «sí» directo a ese mensaje; si no, None."""
    from core.kernel.procedures.clasificador import es_si_directo

    intercambio = await ultimo_intercambio(session, tenant_id, conversation_id)
    # Solo el «sí» a secas: «confirmo el pedido» o «acepto los términos» confirman otra cosa.
    if intercambio is None or not es_si_directo(intercambio.respuesta):
        return None
    return intercambio.mensaje_id, intercambio.pregunta


async def _lo_uso_una_tarea(session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID, mensaje: uuid.UUID) -> bool:
    """¿El motor de procedimientos ya confirmó algo desde que llegó ese mensaje? Entonces ese «sí» era para la tarea."""
    return bool(
        await session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM task_events e JOIN conversation_tasks k ON k.id = e.task_id"
                " AND k.tenant_id = :t WHERE e.tenant_id = :t AND k.conversation_id = :c AND e.type = 'confirmed'"
                " AND e.created_at >= (SELECT m.created_at FROM messages m WHERE m.tenant_id = :t"
                "  AND m.conversation_id = :c AND m.id = :m))"
            ),
            {"t": tenant_id, "c": conversation_id, "m": mensaje},
        )
    )


async def _contestado(
    tenant_id: uuid.UUID, conversation_id: uuid.UUID, tool: str, ya_preguntada: Callable[[str], Awaitable[bool]] | None
) -> uuid.UUID | None:
    """El mensaje del cliente que ya aceptó esta acción, o None. Fail-closed: si algo falla, se pregunta como siempre."""
    if ya_preguntada is None:
        return None
    try:
        async with get_session() as session:
            si = await _si_a_la_pregunta(session, tenant_id, conversation_id)
        if si is None:
            return None
        async with asyncio.timeout(_TIMEOUT_YA_PREGUNTADA_S):
            return si[0] if await ya_preguntada(si[1]) is True else None
    except Exception as exc:
        log.warning("confirmacion_ya_preguntada_fallo", tool=tool, error=type(exc).__name__)
        return None


async def resolver_llamada(
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    tool: str,
    argumentos: Mapping[str, Any],
    ya_preguntada: Callable[[str], Awaitable[bool]] | None = None,
    si_de: uuid.UUID | None = None,
    solo_abrir: bool = False,
) -> bool:
    """True si esta llamada ya está confirmada (consume el pendiente). Si no, deja el pendiente al día.

    `si_de`: el «sí» con el que el sistema (no el modelo) hace la llamada; solo vale si sigue siendo lo último que
    escribió el cliente («sí» y enseguida «no, espera» no ejecuta).

    `solo_abrir`: la llamada la pidió el sistema (`accion_sin_llamar`): deja el pendiente al día y nunca confirma.

    Con la fila bloqueada y tocando solo sus claves: dos turnos a la vez no ejecutan la acción dos
    veces ni pisan el resto del estado de la conversación."""
    contestado = None if solo_abrir else await _contestado(tenant_id, conversation_id, tool, ya_preguntada)
    async with get_session() as session:
        conversacion = (
            await session.execute(
                select(Conversation)
                .where(Conversation.id == conversation_id, Conversation.tenant_id == tenant_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if conversacion is None:
            return False
        entrantes = await leer_entrantes(session, tenant_id, conversation_id)
        estado = dict(conversacion.state)
        pendiente = estado.get(CLAVE)
        ultimo = str(entrantes.ultimo) if entrantes.ultimo is not None else None
        sin_usar = ultimo is not None and estado.get(CLAVE_USADO) != ultimo
        por_pendiente = (
            isinstance(pendiente, Mapping)
            and pendiente.get("tool") == tool
            and pendiente.get("arguments") == argumentos
            and vigente(pendiente, entrantes)
            and (si_de is None or str(si_de) == ultimo)
        )
        # Se relee bajo el bloqueo: si entró otro mensaje mientras tanto, ese «sí» ya no es lo último que dijo.
        # Y si hay otra acción esperando respuesta, el «sí» puede ser para ella.
        otra_espera = isinstance(pendiente, Mapping) and vigente(pendiente, entrantes)
        por_pregunta = (
            contestado is not None
            and str(contestado) == ultimo
            and not otra_espera
            and not await _lo_uso_una_tarea(session, tenant_id, conversation_id, contestado)
        )
        if not solo_abrir and sin_usar and (por_pendiente or por_pregunta):
            estado.pop(CLAVE, None)
            estado[CLAVE_USADO] = ultimo
            conversacion.state = estado
            if not por_pendiente:
                log.info("confirmacion_por_pregunta_del_agente", tool=tool)
            return True
        estado[CLAVE] = {
            "tool": tool,
            "arguments": dict(argumentos),
            "inbound_id": ultimo,
        }
        conversacion.state = estado
        return False


def serializar(pendiente: Mapping[str, Any], propiedades: Collection[str]) -> str:
    """El bloque del prompt, o "" si algo no se puede mostrar tal cual.

    Todo o nada: el modelo tiene que repetir los argumentos completos, así que una clave oculta o
    un valor truncado harían que la repetición nunca coincida."""
    from core.agents.credenciales import es_sensible

    accion = pendiente.get("tool")
    argumentos = pendiente.get("arguments")
    if not isinstance(accion, str) or not _NOMBRE.fullmatch(accion) or not isinstance(argumentos, Mapping):
        return ""
    partes: list[str] = []
    for clave, valor in argumentos.items():
        if clave not in propiedades or clave.startswith("_") or not _NOMBRE.fullmatch(clave) or es_sensible(clave):
            return ""
        medible = valor if isinstance(valor, str) else json.dumps(valor, ensure_ascii=False, sort_keys=True, default=str)
        if len(medible) > MAX_VALOR_CHARS:
            return ""
        partes.append(f"{clave}={escapar(valor)}")
    t = textos()
    linea = t["linea"].format(accion=accion, argumentos=", ".join(partes) or t["sin_argumentos"])
    return "\n".join((t["encabezado"], t["aviso"], linea))


async def para_prompt(
    tenant_id: uuid.UUID, conversation_id: uuid.UUID, pendiente: Any, propiedades: Collection[str]
) -> str:
    """Bloque del pendiente que el cliente acaba de contestar, o "" (el prompt queda como siempre)."""
    if not isinstance(pendiente, Mapping):
        return ""
    async with get_session() as session:
        entrantes = await leer_entrantes(session, tenant_id, conversation_id)
    return serializar(pendiente, propiedades) if vigente(pendiente, entrantes) else ""
