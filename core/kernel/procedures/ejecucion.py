"""Motor de procedimientos con estado (HU-AOS-05, ADR-0112 §2, ADR-0113 §1, ADR-0114).

El LLM propone y el kernel decide: con una tarea en foco, solo se ofrecen y ejecutan las
acciones de su etapa (más las del core), los datos se validan en el servidor (tipo, opciones,
formato y el *resolver* de la habilidad), lo que compromete espera una confirmación explícita y
la tarea se cierra con un evento de dominio del outbox.

Cuándo actúa: siempre que el turno tiene negocio (ADR-0191, HU-AOS-69: el motor ya no es una
bandera por negocio). Sin procedimientos disponibles el turno no tiene foco y ofrece las acciones
de siempre.

Transacciones y efectos (revisión del agente `arquitecto`):
- Antes del efecto, fail-closed: el chequeo de etapa y de confirmación y `action_requested` se
  escriben bajo el lock de la conversación; si la escritura falla, la acción se deniega.
- Después del efecto, el resultado llega siempre al modelo: un fallo al registrar se loguea. Nunca
  hay un lock de BD abierto mientras corre una acción (la clave de idempotencia de la acción es la
  del `tool_call` y un reintento del modelo saldría con otra).
- Orden de bloqueos: conversación → tareas (el mismo de `state.py` y `episodio.py`), también en el
  consumer y en el worker. Cada decisión relee la proyección; lo que se calculó al armar el turno
  solo sirve para el prompt y el filtro inicial de acciones.
- Precondiciones y transiciones solo dentro del turno, con el ejecutor que inyecta el loop (pasa por
  los permisos, la salud del pack y la auditoría de siempre). El consumer y el worker solo fijan
  datos, confirmaciones y cierres; el turno siguiente avanza.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import Any
from zoneinfo import ZoneInfo

from agentcore_contracts import Procedure, Slot, Stage
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import ConversationTask
from core.kernel import state
from core.kernel.procedures import comandos, motor, registro
from core.kernel.procedures.catalogo import CORE_OWNER
from core.kernel.procedures.clasificador import es_si_directo, rechaza_lo_pedido
from core.kernel.procedures.textos import (
    confirmacion_suficiente,
    error_de_resolver,
    mensaje,
    normalizar,
)
from core.kernel.state import Evento, Proyeccion
from core.shared import superficie
from core.shared import turno as turno_vigente
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from core.shared.texto_seguro import MAX_VALOR_CHARS, escapar

log = get_logger(__name__)

# (nombre, args, clave estable) -> resultado: lo inyecta el loop (envuelve su ejecución segura de
# acciones; la clave da la idempotencia de la precondición entre reintentos).
Ejecutor = Callable[[str, dict[str, Any], str], Awaitable[dict[str, Any]]]

_TIMEOUT_RESOLVER_S = 3.0
# Resumen de confirmación que provee un pack (HU-AOS-07): corre al cerrar el turno, sin lock.
_TIMEOUT_RESUMEN_S = 2.0
_SIN_RESUMEN_DEL_PACK = object()
_MAX_LINEAS_RESUMEN = 20
# Opciones vigentes de los datos con `enum` (adenda 2026-12-27 de ADR-0113): tope de todas juntas, como las referencias
# del prompt (ADR-0130 §4). Es solo la oferta: si no alcanza, se ofrece el `enum` completo y el resolver decide al guardar.
_TIMEOUT_OPCIONES_S = 0.5
# Presupuesto de todos los resolvers de un `actualizar_tarea` (corren con la conversación bloqueada).
_PRESUPUESTO_RESOLVERS_S = 5.0
# Marca de "el último inbound fue un botón": ese turno no confirma por texto (el título del botón
# no es un sí escrito por el cliente).
_MARCA_INTERACTIVO = "aos:interactivo"
_TTL_MARCA_S = 900
_MAX_AVANCES = 31  # una vuelta por etapa (el contrato admite hasta 30)
# Vueltas del turno que solo llevaron comandos del hilo y no gastan el tope de vueltas del agente
# (adenda 2026-10-13 de ADR-0113): llevar el estado no es trabajo del cliente. Las negaciones del
# kernel sí cuentan (son el síntoma de un modelo perdido; al agotarse, el kernel pregunta lo que
# falta en vez de escalar).
VUELTAS_LIBRES_DE_COMANDOS = 3


async def _liquidar_seguro(estado: Any, call_id: uuid.UUID, **kw: Any) -> None:
    """Cierre del ledger A2A que no tapa un resultado ya confirmado (HU-AOS-19)."""
    from core.kernel import a2a

    try:
        await a2a.liquidar(estado, call_id, **kw)
    except Exception as exc:
        log.warning("motor_a2a_liquidar_fallo", error=type(exc).__name__)


def _es_lectura(accion: str) -> bool:
    """La acción está marcada como de solo lectura y no crea registros (fail-closed)."""
    from core.mcp.host import mcp_host

    tool = mcp_host.get_tool(accion)
    return tool is not None and bool(getattr(tool, "solo_lectura", False)) and getattr(tool, "crea_registro", None) is None


def _proyectar(resultado: Mapping[str, Any], esquema: Mapping[str, Any]) -> dict[str, Any] | None:
    """Solo las propiedades que declara el `outputSchema` (lo demás no entra como dato)."""
    propiedades = esquema.get("properties")
    if not isinstance(propiedades, Mapping):
        return dict(resultado)
    return {k: v for k, v in resultado.items() if k in propiedades}


class _EncargoIncompleto(Exception):
    """A la sub-tarea de un encargo le faltan datos: se deshace la transacción (HU-AOS-19)."""

    def __init__(self, faltan: list[str]) -> None:
        super().__init__("encargo incompleto")
        self.faltan = faltan


class _ResumenFallo(Exception):
    """El resumen del pack no se pudo leer (excepción, timeout o resumen malformado): no dice nada de
    los datos. Distinto de «el pack respondió sin líneas»."""


class _NoGobierna(Exception):
    """La tarea en foco no la gobierna el motor (no hay foco o el binario no trae su versión)."""


@dataclass(frozen=True)
class _Foco:
    fila: ConversationTask
    tarea: Proyeccion
    proc: Procedure
    stage: Stage


@dataclass
class ResultadoComando:
    ok: bool
    errores: list[str] = field(default_factory=list)
    acciones: list[str] = field(default_factory=list)
    # Tarjeta de estado vigente al terminar el comando (HU-AOS-06): lo que el modelo ve después.
    tarjeta: str = ""
    # Indicación al modelo de un comando que salió bien (HU-AOS-19: "despídete…").
    aviso: str = ""
    # Resultado tipado de un encargo o una consulta (HU-AOS-19 parte 2): dato, nunca instrucción.
    resultado: dict[str, Any] | None = None


@dataclass
class Decision:
    """El motor no deja ejecutar la acción: lo que vuelve al modelo y cómo se audita."""

    resultado: dict[str, Any]
    auditoria: str  # denied | confirmation_required
    args_hash: str = ""


@dataclass
class Previo:
    """Lo que `antes_de_accion` resolvió con la proyección leída bajo lock.

    - `decision`: si no es None, la acción no se ejecuta.
    - `task_id`/`stage`: la tarea y la etapa que gobiernan la acción (None = no la gobierna el
      motor: aplica la confirmación del binding v2 de siempre). `tras_accion` solo registra el
      resultado en esa misma tarea y etapa.
    - `args`: los argumentos efectivos (ligados a los datos de la tarea)."""

    decision: Decision | None = None
    task_id: uuid.UUID | None = None
    stage: str | None = None
    # Argumentos efectivos de una acción gobernada (HU-AOS-07): los del modelo con los datos
    # ligados de la tarea (`motor.ligar_argumentos`). El loop ejecuta, audita y registra ESTOS;
    # None = los del modelo tal cual.
    args: dict[str, Any] | None = None
    # `args` son los que el cliente confirmó, no los que pidió el modelo (adenda 2026-11-22 de
    # ADR-0113): el resultado le avisa al modelo.
    con_lo_confirmado: bool = False

    @property
    def gobernada(self) -> bool:
        return self.task_id is not None


def _secreto() -> str:
    from core.config import get_settings

    return get_settings().app_secret_key


def _clave_marca(tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> str:
    return f"{_MARCA_INTERACTIVO}:{tenant_id}:{conversation_id}"


async def _marcar_interactivo(tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> None:
    try:
        from core.memory.working import get_redis

        await get_redis().set(_clave_marca(tenant_id, conversation_id), "1", ex=_TTL_MARCA_S)
    except Exception as exc:
        log.warning("motor_marca_interactivo_fallo", error=type(exc).__name__)


async def _tomar_marca_interactivo(tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> bool:
    """True si el inbound del turno fue un botón. Si Redis falla, se asume que sí (fail-closed:
    el turno no confirma por texto)."""
    try:
        from core.memory.working import get_redis

        return bool(await get_redis().getdel(_clave_marca(tenant_id, conversation_id)))
    except Exception as exc:
        log.warning("motor_marca_interactivo_lectura_fallo", error=type(exc).__name__)
        return True


_MARCA_CORREO = "motor:correo_dudoso"
_TTL_MARCA_CORREO_S = 24 * 3600


async def _segundo_intento_de_correo(
    tenant_id: uuid.UUID, conversation_id: uuid.UUID, correo: str, texto_cliente: str
) -> bool:
    """True si ese mismo correo ya se rechazó por dudoso en un turno ANTERIOR de la conversación
    (el cliente respondió a la pregunta e insistió). Si no, deja la marca con la huella del
    mensaje del turno: reintentar en el mismo turno, sin preguntarle al cliente, no la pasa. Las
    claves llevan hashes, nunca el correo ni el texto."""
    huella = hashlib.sha256(correo.strip().lower().encode()).hexdigest()[:24]
    turno = hashlib.sha256((texto_cliente or "").encode()).hexdigest()[:24]
    clave = f"{_MARCA_CORREO}:{tenant_id}:{conversation_id}:{huella}"
    try:
        from core.memory.working import get_redis

        redis = get_redis()
        previo = await redis.get(clave)
        if previo is not None:
            previo = previo.decode() if isinstance(previo, bytes) else str(previo)
            if previo != turno:
                return True
        await redis.set(clave, turno, ex=_TTL_MARCA_CORREO_S)
        return False
    except Exception as exc:
        log.warning("motor_marca_correo_fallo", error=type(exc).__name__)
        return True


async def _ultimo_inbound_respondido(session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> Any:
    """Hora del último mensaje del cliente que ya tuvo respuesta: una confirmación por texto solo
    vale para una petición hecha después de él (en el turno inmediatamente anterior)."""
    return (
        await session.execute(
            text(
                "SELECT max(i.created_at) FROM messages i WHERE i.tenant_id = :t AND i.conversation_id = :c "
                "AND i.deleted_at IS NULL AND i.direction = 'inbound' AND i.created_at < ("
                "  SELECT max(o.created_at) FROM messages o WHERE o.tenant_id = :t AND o.conversation_id = :c "
                "  AND o.deleted_at IS NULL AND o.direction = 'outbound')"
            ),
            {"t": tenant_id, "c": conversation_id},
        )
    ).scalar_one_or_none()


def _dato_anulado(peticion: Evento) -> bool:
    """¿Es la petición de un DATO cuyo mensaje no salió? (`_anular_peticion`): ningún «sí» la contesta y el
    siguiente la vuelve a pedir. La de una acción la frena su hash."""
    return (peticion.data.get("target") or {}).get("kind") == "slot" and peticion.data.get("args_hash") == "anulada"


def _fresca(peticion: Evento | None, respondido: Any) -> bool:
    """¿La petición de confirmación es posterior al último mensaje del cliente que ya tuvo
    respuesta? (la hizo el turno inmediatamente anterior o este): solo a esa contesta un sí."""
    return peticion is not None and not _dato_anulado(peticion) and respondido is not None and peticion.created_at > respondido


async def _ultimo_inbound(session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> Any:
    return (
        await session.execute(
            text(
                "SELECT max(created_at) FROM messages WHERE tenant_id = :t AND conversation_id = :c "
                "AND deleted_at IS NULL AND direction = 'inbound'"
            ),
            {"t": tenant_id, "c": conversation_id},
        )
    ).scalar_one_or_none()


async def _renovar_peticion(
    session: AsyncSession, foco: _Foco, peticion: Evento | None, pendiente: Mapping[str, Any]
) -> bool:
    """Un toque del botón de confirmar que no se aceptó (el título del botón llega como mensaje del
    cliente) no puede vencer la petición que el aviso siguiente le pide contestar: sin esto, el mensaje del
    toque era posterior al resumen y el «Sí, confirmo» que pedía el propio aviso salía vencido, otra
    vez el resumen y otro toque (ciclo visto en test, 2026-10-23). Se vuelve a registrar la MISMA
    petición (mismo hash y huella: el resumen que el cliente ya vio) solo si seguía vigente, o sea,
    si era la del turno inmediatamente anterior, y si hay un mensaje suyo posterior que la vencería.
    Una petición que ya estaba vencida no se revive. Bajo el lock."""
    if peticion is None or pendiente.get("kind") == "slot":
        return False
    tenant_id, conversation_id = foco.fila.tenant_id, foco.fila.conversation_id
    if not _fresca(peticion, await _ultimo_inbound_respondido(session, tenant_id, conversation_id)):
        return False
    ultimo = await _ultimo_inbound(session, tenant_id, conversation_id)
    if ultimo is None or peticion.created_at >= ultimo:
        return False
    await _registrar(session, foco.fila, "confirmation_requested", {**_datos_de_peticion(peticion, pendiente), "renovada": True}, "kernel")
    log.info("motor_confirmacion_renovada", task_id=str(foco.fila.id), kind=pendiente.get("kind"))
    return True


async def _contesta_el_mensaje_del_kernel(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID, peticion: Evento | None
) -> bool:
    """¿El mensaje del cliente de este turno contesta DIRECTO el mensaje que llevó la petición?
    (revisión de seguridad, para el sí a secas de un dato): después de la petición salió UN solo
    mensaje al cliente (no fallido: el del kernel) y el último mensaje del cliente es posterior a
    él. Un aviso proactivo ("¿confirmas tu cita? responde sí") o un mensaje de una persona del
    equipo en el medio, o un "sí" escrito antes de ver la pregunta, no confirman el dato."""
    if peticion is None or _dato_anulado(peticion):
        return False
    fila = (
        await session.execute(
            text(
                "SELECT count(*) FILTER (WHERE direction = 'outbound') AS salidas, "
                "max(created_at) FILTER (WHERE direction = 'outbound') AS salida, "
                "max(created_at) FILTER (WHERE direction = 'inbound') AS entrada "
                "FROM messages WHERE tenant_id = :t AND conversation_id = :c AND deleted_at IS NULL "
                "AND created_at > :p AND (direction = 'inbound' OR status <> 'failed')"
            ),
            {"t": tenant_id, "c": conversation_id, "p": peticion.created_at},
        )
    ).first()
    if fila is None or fila.salidas != 1 or fila.salida is None or fila.entrada is None:
        return False
    return bool(fila.entrada > fila.salida)


_MAX_ECO = 2000  # caracteres del mensaje del kernel que se leen
# Instagram rechaza un texto de más de 1000 bytes: la respuesta deja lugar a la pregunta del kernel.
_MAX_ANTES_INSTAGRAM = 600


async def _texto_del_mensaje_del_kernel(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID, peticion: Evento | None
) -> str:
    """El texto del ÚNICO mensaje que salió al cliente después de la petición y que el último mensaje
    del cliente contesta (es posterior a él), o "" si no hay uno claro. Sirve de eco para el
    clasificador: «Sí, confirmo. Todo bien con el anual» solo confirma si el resumen decía «anual»
    (adenda 2026-10-24 de ADR-0113). Con dos mensajes de salida, ninguno o un «sí» escrito antes de
    ver el resumen, no se arriesga nada. Solo se leen los primeros 2000 caracteres."""
    if peticion is None:
        return ""
    filas = (
        await session.execute(
            text(
                f"SELECT left(content, {_MAX_ECO}) AS content, created_at, "
                "(SELECT max(i.created_at) FROM messages i WHERE i.tenant_id = :t AND i.conversation_id = :c "
                " AND i.deleted_at IS NULL AND i.direction = 'inbound' AND i.created_at > :p) AS entrada "
                "FROM messages WHERE tenant_id = :t AND conversation_id = :c "
                "AND deleted_at IS NULL AND direction = 'outbound' AND status <> 'failed' "
                "AND created_at > :p ORDER BY created_at LIMIT 2"
            ),
            {"t": tenant_id, "c": conversation_id, "p": peticion.created_at},
        )
    ).all()
    if len(filas) != 1 or not filas[0].content or filas[0].entrada is None:
        return ""
    return str(filas[0].content) if filas[0].entrada > filas[0].created_at else ""


async def _mensaje_contestado_por_el_turno(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID, peticion: Evento | None, texto_cliente: str
) -> str:
    """Como `_texto_del_mensaje_del_kernel`, más estricto, para el «sí» a secas (revisión de seguridad
    2026-12-22): el texto del único mensaje que salió después de la petición, o "" si
    - hubo otra salida, aunque fallara (un resumen partido con un pedazo que no llegó);
    - todavía está en cola: el cliente no lo ha visto;
    - lo que el turno lee no es exactamente lo que el cliente escribió DESPUÉS de esa salida: un «sí»
      escrito antes, que el debounce juntó con un «gracias» posterior, no contesta el resumen."""
    if peticion is None:
        return ""
    filas = (
        await session.execute(
            text(
                f"SELECT direction, status, left(content, {_MAX_ECO}) AS content FROM messages "
                "WHERE tenant_id = :t AND conversation_id = :c AND deleted_at IS NULL AND created_at > :p "
                "ORDER BY created_at, id LIMIT 12"
            ),
            {"t": tenant_id, "c": conversation_id, "p": peticion.created_at},
        )
    ).all()
    salidas = [i for i, f in enumerate(filas) if f.direction == "outbound"]
    if len(filas) == 12 or len(salidas) != 1 or filas[salidas[0]].status not in ("sent", "delivered", "read"):
        return ""
    escrito = " ".join(str(f.content or "") for f in filas[salidas[0] + 1 :])
    if not normalizar(escrito) or normalizar(escrito) != normalizar(texto_cliente):
        return ""
    return str(filas[salidas[0]].content or "")


def _contesta_el_resumen(eco: str, peticion: Evento | None, pendiente: Mapping[str, Any]) -> bool:
    """¿`eco` (el único mensaje que salió después de la petición y que el cliente contesta) es el
    resumen que armó el kernel? Solo a ese mensaje un «sí» a secas confirma una acción o una etapa
    (adenda 2026-12-22 de ADR-0113). No vale si la petición se renovó (el mensaje que contesta es un
    aviso, no el resumen), si el resumen pide aceptar documentos (ahí se exige la frase explícita) ni
    si el texto llegó cortado y no se sabe si los pide."""
    if not eco or len(eco) >= _MAX_ECO or pendiente.get("kind") not in ("action", "stage"):
        return False
    if peticion is None or peticion.data.get("renovada"):
        return False
    from core.kernel.confirmacion import rotulos_del_playbook

    rotulos = rotulos_del_playbook().textos
    encabezado = rotulos["encabezado"].partition("{")[0].strip()
    return bool(encabezado) and encabezado in eco and rotulos["encabezado_documentos"] not in eco


def _datos_de_peticion(peticion: Evento | None, pendiente: Mapping[str, Any]) -> dict[str, Any]:
    """Los datos para volver a pedir la MISMA confirmación (target, hash de args y huella)."""
    data: dict[str, Any] = {"target": {"kind": pendiente.get("kind"), "name": pendiente.get("name")}}
    for clave in ("args_hash", "resumen"):
        if peticion is not None and peticion.data.get(clave) and not _dato_anulado(peticion):
            data[clave] = peticion.data[clave]
    return data


def _dio_un_dato_nuevo(eventos: Sequence[Evento], al_empezar: int) -> bool:
    """¿En este turno el modelo guardó un dato del cliente que no estaba, o con otro valor? (repetir
    uno igual también deja `slot_set`)."""
    antes: dict[str, Any] = {}
    for e in eventos:
        if e.type == "slot_cleared" and e.seq <= al_empezar:
            antes.pop(str(e.data.get("slot")), None)
        elif e.type == "slot_set":
            nombre, valor = str(e.data.get("slot")), e.data.get("value")
            if e.seq <= al_empezar:
                antes[nombre] = valor
            elif e.data.get("source") == "llm" and (nombre not in antes or antes[nombre] != valor):
                return True
    return False


def rotulos_de(proc: Procedure | None) -> dict[str, str]:
    """Rótulos humanos de los datos que publicó la habilidad dueña del procedimiento
    (`MCPHost.register_rotulos`, adenda 2026-10-13); {} si no publicó."""
    if proc is None:
        return {}
    from core.mcp.host import mcp_host

    return mcp_host.get_rotulos(proc.owner)


# Máximo de mensajes del cliente que se revisan para saber si dijo un dato (adenda 2026-10-12).
_MAX_INBOUND_DICHOS = 100


async def _lo_dicho_por_el_cliente(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID, customer_id: uuid.UUID
) -> tuple[list[str], list[str]]:
    """(textos que escribió el cliente en la conversación, teléfonos del canal). Una consulta:
    los últimos mensajes entrantes (texto y transcripción de audio o imagen) y el teléfono
    verificado por el canal (`contact_phone`, `external_id`). El id `whatsapp:<n>@lid` no es un
    teléfono (HU-CONN-34): no se ofrece como dato verificado."""
    filas = (
        await session.execute(
            text(
                "SELECT 'm' AS k, left(coalesce(m.content, ''), 2000) || ' ' || left(coalesce(m.media_transcription, ''), 2000) AS t "
                "FROM (SELECT content, media_transcription FROM messages WHERE tenant_id = :t "
                "AND conversation_id = :c AND deleted_at IS NULL AND direction = 'inbound' "
                "ORDER BY created_at DESC LIMIT :n) m "
                "UNION ALL SELECT 'p', coalesce(contact_phone, '') || ' ' || "
                "CASE WHEN external_id LIKE '%@lid' THEN '' ELSE coalesce(external_id, '') END "
                "FROM customers WHERE tenant_id = :t AND id = :cu"
            ),
            {"t": tenant_id, "c": conversation_id, "cu": customer_id, "n": _MAX_INBOUND_DICHOS},
        )
    ).all()
    return [str(f.t) for f in filas if f.k == "m"], [str(f.t) for f in filas if f.k == "p"]


# ---------------------------------------------------------------- utilidades de BD


@asynccontextmanager
async def _con_lock(tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> AsyncIterator[AsyncSession]:
    """Una transacción con la fila de la conversación bloqueada (conversación → tareas)."""
    from core.db.session import get_session

    async with get_session() as session:
        await _bloquear_conversacion(session, tenant_id, conversation_id)
        yield session


async def _bloquear_conversacion(session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> None:
    await session.execute(
        text("SELECT 1 FROM conversations WHERE tenant_id = :t AND id = :c FOR UPDATE"),
        {"t": tenant_id, "c": conversation_id},
    )


async def _foco(
    session: AsyncSession, tenant_id: uuid.UUID, conversation_id: uuid.UUID, permitidos: frozenset[str]
) -> _Foco | None:
    filas = await state.tareas_abiertas(session, tenant_id=tenant_id, conversation_id=conversation_id)
    fila = next((f for f in filas if f.status == "active" and f.stack_position == 0), None)
    if fila is None:
        return None
    tarea = state.proyeccion_de(fila)
    proc = registro.definicion(tarea.procedure_id, tarea.procedure_version)
    stage = motor.etapa(proc, tarea.stage) if proc is not None else None
    if proc is None or stage is None:
        log.info("motor_tarea_sin_definicion", procedure_id=tarea.procedure_id, version=tarea.procedure_version)
        return None
    if not registro.gobernable(proc, permitidos):
        # La habilidad se deshabilitó o se auto-desactivó para el negocio (ADR-0024).
        log.info("motor_tarea_de_habilidad_no_disponible", procedure_id=tarea.procedure_id)
        return None
    return _Foco(fila=fila, tarea=tarea, proc=proc, stage=stage)


async def _eventos(session: AsyncSession, foco: _Foco) -> list[Evento]:
    return await state.eventos_de_tarea(
        session, tenant_id=foco.fila.tenant_id, conversation_id=foco.fila.conversation_id, task_id=foco.fila.id
    )


async def _registrar(
    session: AsyncSession, fila: ConversationTask, tipo: str, data: Mapping[str, Any], actor: str
) -> ConversationTask:
    registrada = await state.registrar(
        session,
        tenant_id=fila.tenant_id,
        conversation_id=fila.conversation_id,
        task_id=fila.id,
        tipo=tipo,
        data=data,
        actor=actor,
        turn_id=turno_vigente.turno_id(),
    )
    if tipo in _VENCEN_ARGS_PEDIDOS:
        await _borrar_args_de_la_tarea(session, fila)
    return registrada


# Args de la última confirmación de acción que pidió el kernel (`conversations.state`): el modelo
# relee solo texto (ADR-0130) y al volver a llamar la acción tras el «Sí, confirmo» puede reescribir
# un argumento libre; con esto se ejecuta lo que el cliente vio. Es mutable (no `task_events`, que
# es append-only) porque lleva datos personales: se borra al ejecutarse la acción.
_CLAVE_ARGS_PEDIDOS = "accion_por_confirmar"


async def _leer_args_pedidos(s: AsyncSession, foco: _Foco) -> Any:
    return (
        await s.execute(
            text("SELECT state -> :k FROM conversations WHERE tenant_id = :t AND id = :c"),
            {"k": _CLAVE_ARGS_PEDIDOS, "t": foco.fila.tenant_id, "c": foco.fila.conversation_id},
        )
    ).scalar_one_or_none()


async def _guardar_args_pedidos(s: AsyncSession, foco: _Foco, accion: str, h: str, args: Mapping[str, Any]) -> None:
    valor = {"task_id": str(foco.fila.id), "action": accion, "args_hash": h, "args": dict(args)}
    await s.execute(
        text(
            "UPDATE conversations SET state = jsonb_set(coalesce(state, '{}'::jsonb), ARRAY[CAST(:k AS text)],"
            " CAST(:v AS jsonb)) WHERE tenant_id = :t AND id = :c"
        ),
        {
            "k": _CLAVE_ARGS_PEDIDOS, "v": json.dumps(valor, ensure_ascii=False, default=str),
            "t": foco.fila.tenant_id, "c": foco.fila.conversation_id,
        },
    )


async def _borrar_args_pedidos(s: AsyncSession, foco: _Foco, accion: str | None = None) -> None:
    await _borrar_args_de_la_tarea(s, foco.fila, accion)


async def _borrar_args_de_la_tarea(s: AsyncSession, fila: ConversationTask, accion: str | None = None) -> None:
    """Quita `accion_por_confirmar` si es de esa tarea (y de esa acción, si se indica)."""
    await s.execute(
        text(
            "UPDATE conversations SET state = state - CAST(:k AS text) WHERE tenant_id = :t AND id = :c"
            " AND state -> :k ->> 'task_id' = :task AND (CAST(:a AS text) IS NULL OR state -> :k ->> 'action' = :a)"
        ),
        {"k": _CLAVE_ARGS_PEDIDOS, "t": fila.tenant_id, "c": fila.conversation_id, "task": str(fila.id), "a": accion},
    )


# Eventos tras los que una confirmación pedida ya no puede valer: los args guardados se borran.
_VENCEN_ARGS_PEDIDOS = frozenset({"stage_entered", "revalidated", *state.TERMINALES, "episode_expired"})


def _evento_por_seq(eventos: Sequence[Evento], seq: Any) -> Evento | None:
    return next((e for e in eventos if e.seq == seq), None)


async def _confirmar_pendiente(session: AsyncSession, foco: _Foco, actor: str = "kernel") -> None:
    """`confirmed` de lo que la tarea tiene pendiente, con el hash de args de la petición."""
    pendiente = foco.tarea.pending_confirmation or {}
    peticion = _evento_por_seq(await _eventos(session, foco), pendiente.get("seq"))
    data: dict[str, Any] = {"target": {"kind": pendiente.get("kind"), "name": pendiente.get("name")}}
    if peticion is not None and peticion.data.get("args_hash"):
        data["args_hash"] = peticion.data["args_hash"]
    await _registrar(session, foco.fila, "confirmed", data, actor)


async def _devolver_control(session: AsyncSession, fila: ConversationTask, proc: Procedure | None) -> None:
    """Al cerrar la tarea en foco, la primera en pausa vuelve al foco (`returnControl`)."""
    if proc is not None and proc.completion is not None and not proc.completion.returnControl:
        return
    filas = await state.tareas_abiertas(session, tenant_id=fila.tenant_id, conversation_id=fila.conversation_id)
    pausada = next((f for f in filas if f.status == "suspended"), None)
    if pausada is not None and not any(f.status == "active" and f.stack_position == 0 for f in filas):
        await _registrar(session, pausada, "resumed", {}, "kernel")


async def _cancelar_lo_cerrado(tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> None:
    """Cancela las tareas de un procedimiento que la superficie cierra, con su confirmación pendiente, salvo la que ya
    tiene el dato que la deja terminar (ADR-0235, HU-TDA-12). Sin superficie no consulta nada."""
    reglas = superficie.reglas()
    if reglas is None or not reglas.procedimientos_cerrados:
        return
    async with _con_lock(tenant_id, conversation_id) as s:
        for fila in await state.tareas_abiertas(s, tenant_id=tenant_id, conversation_id=conversation_id):
            dato = reglas.procedimientos_cerrados.get(fila.procedure_id)
            if dato is None or motor.valores(state.proyeccion_de(fila)).get(dato) is not None:
                continue
            await _registrar(s, fila, "cancelled", {"reason": "superficie"}, "kernel")
            await _devolver_control(s, fila, None)
            log.info("motor_tarea_cerrada_por_superficie", procedure_id=fila.procedure_id)


async def _completar(session: AsyncSession, foco_fila: ConversationTask, proc: Procedure | None, motivo: str) -> None:
    await _registrar(session, foco_fila, "completed", {"reason": motivo}, "kernel")
    await _devolver_control(session, foco_fila, proc)


# ---------------------------------------------------------------- cambios de datos (HU-AOS-07)


def _previo(tarea: Proyeccion, nombre: str, nuevo: Any) -> int | None:
    """El `seq` del valor anterior si el dato ya tenía OTRO valor; None si es nuevo o el mismo."""
    meta = tarea.slots.get(nombre)
    if not isinstance(meta, Mapping) or meta.get("value") is None or meta.get("value") == nuevo:
        return None
    return int(meta.get("seq") or 0)


async def _invalidar_y_retroceder(
    s: AsyncSession, foco: _Foco, cambiados: Mapping[str, int], escritos: set[str]
) -> _Foco:
    """Borra (`slot_cleared`) los datos que una acción fijó después del valor viejo de un dato que
    cambió y, si una etapa anterior del camino ya no cumple sus datos, vuelve a ella
    (`stage_entered` hacia atrás, que también descarta la confirmación pendiente)."""
    viejos = motor.dependientes(foco.tarea, min(cambiados.values()), frozenset(escritos))
    for nombre in viejos:
        fila = await _registrar(s, foco.fila, "slot_cleared", {"slot": nombre, "reason": "dato_cambiado"}, "kernel")
        foco = _Foco(fila=fila, tarea=state.proyeccion_de(fila), proc=foco.proc, stage=foco.stage)
    destino = motor.etapa_de_retroceso(foco.proc, foco.tarea)
    if destino is not None:
        fila = await _registrar(
            s, foco.fila, "stage_entered", {"from_stage": foco.stage.id, "to_stage": destino.id}, "kernel"
        )
        foco = _Foco(fila=fila, tarea=state.proyeccion_de(fila), proc=foco.proc, stage=destino)
    if viejos or destino is not None:
        log.info(
            "motor_dato_cambiado", procedure_id=foco.proc.id, invalidados=len(viejos),
            retrocede=destino.id if destino is not None else None,
        )
    return foco


# ---------------------------------------------------------------- validación de datos


async def _validar_dato(
    proc: Procedure, nombre: str, slot: Slot, valor: Any, ctx: Any, datos: dict[str, Any], permitidos: frozenset[str]
) -> tuple[Any, str | None]:
    """Valor normalizado o el error de negocio en lenguaje claro."""
    v, rechazo = motor.validar_valor(slot, valor)
    if rechazo is not None:
        if rechazo.codigo == "enum_invalido":
            return None, mensaje("enum_invalido", dato=nombre)
        return None, mensaje(rechazo.codigo, dato=nombre, esperado=rechazo.detalle)
    if slot.resolver is None:
        return v, None
    r = registro.resolver(slot.resolver, permitidos)
    if r is None or r.validar is None:
        return None, mensaje("resolver_no_disponible", dato=nombre)
    try:
        async with asyncio.timeout(_TIMEOUT_RESOLVER_S):
            veredicto = await r.validar(v, ctx, dict(datos))
    except Exception as exc:
        log.warning("motor_resolver_fallo", procedure_id=proc.id, resolver=slot.resolver, error=type(exc).__name__)
        return None, mensaje("resolver_no_disponible", dato=nombre)
    if not veredicto.ok:
        return None, mensaje("resolver_rechazo", dato=nombre, error=error_de_resolver(veredicto.error))
    return (veredicto.value if veredicto.value is not None else v), None


Opciones = dict[str, tuple[str, ...]]
# Lo ya resuelto en el turno, por procedimiento, versión y datos. `None` en la clave sin datos = falló: no se reintenta.
CacheDeOpciones = dict[tuple[str, str, str], Opciones | None]
# Lo mismo para los requisitos adelantados; `None` = falló en este turno.
CacheDeRequisitos = dict[tuple[str, str, str], tuple[str, ...] | None]
# (dato que falta, dato guardado que puede traerlo) por los datos de la tarea.
CacheDeDentro = dict[str, tuple[tuple[str, str], ...]]


def _enum_con_opciones(proc: Procedure, permitidos: frozenset[str]) -> dict[str, tuple[Slot, Any]]:
    """Los datos que escribe el modelo con `enum` y un resolver que sabe cuáles valen hoy: (dato, `candidatos`)."""
    salida: dict[str, tuple[Slot, Any]] = {}
    for n, slot in comandos.escribibles(proc).items():
        r = registro.resolver(slot.resolver, permitidos) if slot.enum and slot.resolver else None
        if r is not None and r.candidatos is not None:
            salida[n] = (slot, r.candidatos)
    return salida


async def _leer_opciones(con_enum: Mapping[str, tuple[Slot, Any]], ctx: Any, datos: Mapping[str, Any]) -> Opciones:
    """Las opciones que valen hoy de cada dato, en el orden del procedimiento (vacía si no vale ninguna)."""
    salida: Opciones = {}
    for nombre, (slot, candidatos) in con_enum.items():
        activas = {str(o) for o in await candidatos(ctx, dict(datos))}
        salida[nombre] = tuple(v for v in slot.enum or () if v in activas)
    return salida


async def opciones_vigentes(
    foco: _Foco | None, ctx: Callable[[], Any], permitidos: frozenset[str], cache: CacheDeOpciones
) -> Opciones:
    """Las opciones que valen hoy de los datos con `enum` de la tarea en foco, según los `candidatos` de su resolver
    (las formas de pago activas del agente). Solo los datos RECORTADOS: si valen todas, si no vale ninguna o si el
    resolver falla, el dato no sale y el modelo ve lo de siempre. Nunca lanza. Va sin una sesión de base abierta: el
    resolver abre la suya."""
    if foco is None or _de_otro_agente(foco.fila):
        return {}
    con_enum = _enum_con_opciones(foco.proc, permitidos)
    if not con_enum:
        return {}
    datos = motor.valores(foco.tarea)
    fallo = (foco.proc.id, foco.proc.version, "")
    clave = (foco.proc.id, foco.proc.version, motor.hash_args(datos))
    if fallo in cache:
        return {}
    if (sabidas := cache.get(clave)) is not None:
        return sabidas
    salida: Opciones = {}
    try:
        async with asyncio.timeout(_TIMEOUT_OPCIONES_S):
            leidas = await _leer_opciones(con_enum, ctx(), datos)
        for nombre, vigentes in leidas.items():
            if not vigentes:
                log.warning("motor_dato_sin_opciones", procedure_id=foco.proc.id, dato=nombre)
            elif len(vigentes) < len(con_enum[nombre][0].enum or ()):
                salida[nombre] = vigentes
    except Exception as exc:
        log.warning("motor_opciones_fallo", procedure_id=foco.proc.id, error=type(exc).__name__)
        cache[fallo] = None
        return {}
    cache[clave] = salida
    return salida


def datos_al_iniciar(proc: Procedure, permitidos: frozenset[str]) -> dict[str, tuple[Slot, Any]]:
    """Los datos que se pueden guardar al abrir el recorrido (adenda 2026-12-28 de ADR-0113): solo los que se eligen de
    una lista que el servidor conoce, públicos y sin confirmación propia. Los demás dependen del orden de las etapas."""
    return {
        n: (s, c) for n, (s, c) in _enum_con_opciones(proc, permitidos).items()
        if s.dataClass == "public" and not s.confirm
    }


async def opciones_al_iniciar(
    candidatos: Sequence[Procedure], ctx: Callable[[], Any], permitidos: frozenset[str], cache: CacheDeOpciones
) -> Opciones:
    """Los datos que ofrece `iniciar_procedimiento`, con TODAS las opciones que valen hoy. Al revés que con la tarea en
    foco, un dato que no se pudo leer o sin opciones no se ofrece: nunca sale el `enum` completo. Tampoco un nombre que
    dos recorridos usan con opciones distintas: el modelo no sabría cuál vale. Nunca lanza."""
    salida: Opciones = {}
    ambiguos: set[str] = set()
    for proc in candidatos:
        con_enum = datos_al_iniciar(proc, permitidos)
        if not con_enum:
            continue
        clave = ("iniciar", proc.id, proc.version)
        if clave not in cache:
            try:
                async with asyncio.timeout(_TIMEOUT_OPCIONES_S):
                    cache[clave] = await _leer_opciones(con_enum, ctx(), {})
            except Exception as exc:
                log.warning("motor_opciones_fallo", procedure_id=proc.id, error=type(exc).__name__)
                cache[clave] = None
        for nombre, vigentes in (cache[clave] or {}).items():
            if not vigentes:
                continue
            if salida.setdefault(nombre, vigentes) != vigentes:
                ambiguos.add(nombre)
    if ambiguos:
        log.warning("motor_datos_de_inicio_ambiguos", datos=sorted(ambiguos))
    return {n: v for n, v in salida.items() if n not in ambiguos}


async def _consultar_requisitos(
    foco: _Foco, accion: str, args: Mapping[str, Any], ctx: Callable[[], Any], permitidos: frozenset[str], timeout: float
) -> dict[str, Any] | None:
    """Lo que responde el pack (`register_requisitos`) sobre una acción por confirmar. Lanza si falla o tarda."""
    from core.mcp.host import mcp_host

    registrado = mcp_host.get_requisitos(accion)
    if registrado is None or registrado[1] not in permitidos:
        return None
    # Solo lo que el modelo puede guardar en ESTA versión del procedimiento: en una release congelada sin esos
    # datos, pedirlos sería un bucle.
    guardables = frozenset(n for n, slot in foco.proc.slots.items() if not str(slot.setBy or "").startswith("action:"))
    async with asyncio.timeout(timeout):
        falta = await registrado[0](dict(args), ctx(), motor.valores(foco.tarea), guardables)
    return dict(falta) if falta else None


async def requisitos_adelantados(
    foco: _Foco | None, ctx: Callable[[], Any], permitidos: frozenset[str], cache: CacheDeRequisitos
) -> tuple[str, ...]:
    """Los datos que la acción por confirmar de la etapa SIGUIENTE va a exigir, para pedirlos junto con los de esta
    (adenda 2026-12-28 de ADR-0113). Vacío si la etapa no le pide nada al cliente. Es solo la oferta: no frena la etapa.
    Nunca lanza y va sin una sesión de base abierta, como `opciones_vigentes`."""
    if foco is None or _de_otro_agente(foco.fila) or not motor.siguientes_datos(foco.proc, foco.stage, foco.tarea):
        return ()
    proxima = motor.siguiente(foco.proc, foco.stage)
    accion = proxima.exitWhen.action if proxima is not None and proxima.exitWhen is not None else None
    if proxima is None or not accion or not motor.requiere_confirmacion(proxima, accion):
        return ()
    fallo = (foco.proc.id, foco.proc.version, "")
    clave = (foco.proc.id, foco.proc.version, f"{foco.stage.id}:{motor.hash_args(motor.valores(foco.tarea))}")
    if fallo in cache:
        return ()
    if (sabidos := cache.get(clave)) is not None:
        return sabidos
    try:
        falta = await _consultar_requisitos(foco, accion, {}, ctx, permitidos, _TIMEOUT_OPCIONES_S)
    except Exception as exc:
        log.warning("motor_requisitos_fallo", accion=accion, error=type(exc).__name__)
        cache[fallo] = None
        return ()
    salida = _faltantes(foco, falta)
    cache[clave] = salida
    return salida


def _accion_con_requisitos(proc: Procedure) -> str | None:
    from core.mcp.host import mcp_host

    return next((a for s in proc.stages for a in s.actions if mcp_host.get_requisitos(a) is not None), None)


async def datos_que_exige_la_accion(
    foco: _Foco, ctx: Callable[[], Any], permitidos: frozenset[str]
) -> tuple[str, ...]:
    """Los datos que el modelo puede guardar, que exige la acción por confirmar y que todavía no están. En cualquier etapa.
    Puede lanzar; va sin una sesión de base abierta."""
    accion = _accion_con_requisitos(foco.proc)
    if accion is None:
        return ()
    falta = await _consultar_requisitos(foco, accion, {}, ctx, permitidos, _TIMEOUT_OPCIONES_S)
    return _faltantes(foco, falta)


def _faltantes(foco: _Foco, falta: Mapping[str, Any] | None) -> tuple[str, ...]:
    nombres = (falta or {}).get("missing_fields")
    vals, escribibles = motor.valores(foco.tarea), comandos.escribibles(foco.proc)
    return tuple(
        n for n in dict.fromkeys(nombres if isinstance(nombres, list | tuple) else ())
        if isinstance(n, str) and n in escribibles and vals.get(n) is None
    )


async def _datos_del_recorrido_anterior(
    tenant_id: uuid.UUID, conversation_id: uuid.UUID, customer_id: uuid.UUID, procedure_id: str, dueno: uuid.UUID | None
) -> dict[str, Any]:
    """Lo que el cliente dio en el último recorrido igual, del mismo agente, que empezó y TERMINÓ en este tramo de la
    conversación. {} si no hay, si retiró el permiso de tratar sus datos o si son de antes de borrar su memoria."""
    from core import consentimiento
    from core.db.session import get_session

    async with get_session() as s:
        permiso = await consentimiento.ultima_fila(s, tenant_id, customer_id)
        if permiso is not None and permiso.estado == consentimiento.REVOCADO:
            return {}
        slots = (
            await s.execute(
                text(
                    "SELECT t.slots FROM conversation_tasks t "
                    "JOIN conversations c ON c.tenant_id = t.tenant_id AND c.id = t.conversation_id "
                    "JOIN customers cu ON cu.tenant_id = c.tenant_id AND cu.id = c.customer_id "
                    "WHERE t.tenant_id = :t AND t.conversation_id = :c AND c.customer_id = :cu AND t.procedure_id = :p "
                    "AND t.status = 'completed' AND t.parent_task_id IS NULL AND t.created_at >= c.episode_started_at "
                    "AND (cu.memory_purged_at IS NULL OR t.created_at > cu.memory_purged_at) "
                    "AND t.owner_instance_id IS NOT DISTINCT FROM CAST(:dueno AS uuid) "
                    "ORDER BY t.completed_at DESC LIMIT 1"
                ),
                {"t": tenant_id, "c": conversation_id, "cu": customer_id, "p": procedure_id, "dueno": dueno},
            )
        ).scalar_one_or_none()
    return {
        str(n): m["value"] for n, m in (slots or {}).items()
        if isinstance(m, Mapping) and m.get("source") == "llm" and m.get("value") is not None
    }


async def datos_dentro_de_otros(
    foco: _Foco | None, ctx: Callable[[], Any], permitidos: frozenset[str], cache: CacheDeDentro
) -> tuple[tuple[str, str], ...]:
    """Los datos que exige la acción por confirmar y que, según el pack, pueden venir dentro de otro ya guardado (la ciudad
    en la dirección). Vale en cualquier etapa: se avisa al guardar, no al pedir (adenda 2026-12-28 c de ADR-0113). El
    motor no los separa: lo decide el modelo. Nunca lanza y va sin una sesión de base abierta."""
    if foco is None or _de_otro_agente(foco.fila):
        return ()
    accion = _accion_con_requisitos(foco.proc)
    if accion is None:
        return ()
    vals = motor.valores(foco.tarea)
    clave = f"{foco.proc.id}:{foco.proc.version}:{motor.hash_args(vals)}"
    if clave not in cache:
        cache[clave] = ()
        try:
            falta = await _consultar_requisitos(foco, accion, {}, ctx, permitidos, _TIMEOUT_OPCIONES_S)
        except Exception as exc:
            log.warning("motor_requisitos_fallo", accion=accion, error=type(exc).__name__)
            return ()
        dentro, escribibles = (falta or {}).get("inside_of"), comandos.escribibles(foco.proc)
        cache[clave] = tuple(
            (n, en) for n, en in (dentro.items() if isinstance(dentro, Mapping) else ())
            if n in escribibles and vals.get(n) is None and en in escribibles and vals.get(en) is not None
        )
    return cache[clave]


def _contexto_de_herramienta(
    conversation_id: uuid.UUID,
    customer_id: uuid.UUID,
    channel: str,
    clave: str,
    identidad: Any = None,
    en_prueba: bool = False,
) -> Any:
    """`identidad` (HU-AOS-19): el agente destino de un encargo; sus resolvers corren con su
    identidad y sin escribir memoria."""
    from core.mcp.host import new_tool_context
    from core.mcp.sandbox import SandboxPrueba
    from core.shared import release_vigente

    agente = identidad or release_vigente.agente_del_turno()
    conocimiento = agente.content.get("knowledge") if agente is not None else None
    return new_tool_context(
        conversation_id=conversation_id,
        customer_id=customer_id,
        idempotency_key=clave,
        channel=channel,
        # Mismo permiso de memoria que el loop (ADR-0114 §3, HU-AOS-15); None en legacy.
        write_namespaces=frozenset() if identidad is not None else release_vigente.write_namespaces_del_turno(),
        # Misma identidad del agente en foco que el loop (ADR-0145 §5); None en legacy.
        agent_id=agente.agent_id if agente is not None else None,
        agent_version_id=agente.version_id if agente is not None else None,
        knowledge=conocimiento if isinstance(conocimiento, dict) else None,
        sandbox=SandboxPrueba.de_contexto(conversation_id) if en_prueba else None,
    )


# ---------------------------------------------------------------- contexto del turno


class ContextoMotor:
    """El motor durante un turno del loop."""

    def __init__(
        self,
        *,
        tenant_id: uuid.UUID,
        conversation_id: uuid.UUID,
        customer_id: uuid.UUID,
        channel: str,
        procedimientos: dict[str, Procedure],
        herramientas_base: list[Any],
        candidatas: list[Any],
        tarjeta: str = "",
        foco: _Foco | None = None,
        texto_cliente: str = "",
        por_boton: bool = False,
        seq_al_empezar: dict[uuid.UUID, int] | None = None,
        permitidos: frozenset[str] = frozenset(),
        confirmar_tambien: frozenset[str] = frozenset(),
        abiertas: frozenset[str] = frozenset(),
        abiertas_propias: frozenset[str] | None = None,
        sin_gobierno: str | None = None,
        de_la_release: dict[str, Procedure] | None = None,
        packs_de_la_release: frozenset[str] | None = None,
        declaradas_por_el_agente: frozenset[str] | None = None,
        a2a: Any = None,
        colaboracion: Any = None,
        opciones: Opciones | None = None,
        cache_de_opciones: CacheDeOpciones | None = None,
        cache_de_requisitos: CacheDeRequisitos | None = None,
    ) -> None:
        # Opciones recortadas de los datos de la tarea en foco (`opciones_vigentes`): se renuevan con el foco.
        self._opciones: Opciones = dict(opciones or {})
        self._cache_de_opciones: CacheDeOpciones = cache_de_opciones if cache_de_opciones is not None else {}
        self._cache_de_requisitos: CacheDeRequisitos = cache_de_requisitos if cache_de_requisitos is not None else {}
        self._cache_de_dentro: CacheDeDentro = {}
        # Datos que ofrece `iniciar_procedimiento` (`opciones_al_iniciar`): solo sin tarea en foco.
        self._al_iniciar: Opciones = {}
        # Prueba del panel (HU-ARCH-14): lo que escriben las acciones vive en su sandbox, y el resumen se lee de ahí.
        # Lo fija `contexto_del_motor` con lo que sabe el loop.
        self.en_prueba = False
        # HU-AOS-20: banderas de la colaboración del negocio (`banderas.Colaboracion`), ya leídas
        # con el resto de banderas del turno; las usa el verificador (horarios y preguntas).
        self.colaboracion = colaboracion
        self.tenant_id = tenant_id
        self.conversation_id = conversation_id
        self.customer_id = customer_id
        self.channel = channel
        self.procedimientos = procedimientos
        self._permitidos = permitidos
        # Acciones con `requiresConfirmation` en el binding del negocio: el motor también las
        # confirma (con su puerta, atada a los args), además de las que pide el procedimiento.
        self._confirmar_tambien = confirmar_tambien
        self.tarjeta = tarjeta
        self.texto_cliente = texto_cliente
        # El mensaje del turno fue el toque de un botón: su título no es un sí escrito.
        self.por_boton = por_boton
        self.ejecutor: Ejecutor | None = None
        # HU-AOS-19: ejecuta la acción de una consulta con la identidad del agente que responde.
        self.ejecutor_de_consulta: Any = None
        # Datos de la tarea en foco que el motor fijó en ESTE turno por `actualizar_tarea` (todo o
        # nada: solo los aceptados). Evidencia del verificador para "anoté tu dirección" (ADR-0119).
        self.datos_fijados: set[str] = set()
        # El modelo ya intentó guardar un dato personal en este turno: no se le insiste con los del recorrido anterior.
        self._intento_guardar = False
        self._base = list(herramientas_base)
        self._candidatas = list(candidatas)
        # Captar leads es del core pero se comporta como la acción de una habilidad (ADR-0193 §2): no se ofrece en
        # cualquier etapa ni se salta el lock.
        from core.shared.captar_leads import ACCIONES_CAPTAR_LEADS

        self._core = frozenset(
            t.name
            for t in self._base
            if getattr(t, "plugin_id", "") == CORE_OWNER and t.name not in ACCIONES_CAPTAR_LEADS
        )
        self._foco = foco
        self._foco_al_empezar = foco is not None
        self._seq_al_empezar = dict(seq_al_empezar or {})
        # Procedimientos con una tarea abierta: no son candidatos de `iniciar_procedimiento`.
        self._abiertas = frozenset(abiertas)
        # HU-AOS-20: las que viajan con un handoff (sin las pausadas de otro especialista).
        self._abiertas_propias = frozenset(abiertas if abiertas_propias is None else abiertas_propias)
        # Procedimiento de la tarea activa en foco que el motor no gobierna (versión fuera del
        # binario o habilidad deshabilitada): queda el flujo v2 de respaldo y SUS puertas no se
        # ocultan (las de los demás procedimientos, sí).
        self._sin_gobierno = sin_gobierno
        # HU-AOS-16: con release, las puertas se calculan sobre TODOS los procedimientos
        # publicados de la release (no solo los del agente en foco: un especialista que ligue
        # una puerta sin declarar el procedimiento no recupera el camino de siempre), y la
        # oferta y la negación son fail-closed por scope (packs de la release) y por agente
        # (lo que su versión declara). None = sin release: lo de siempre.
        self._de_la_release = de_la_release
        self._packs = packs_de_la_release
        self._del_agente = declaradas_por_el_agente
        # HU-AOS-19: colaboración A2A del turno (`handoff.ContextoA2A`), o None sin grafo.
        self._a2a = a2a
        self._plugin_de = {
            t.name: getattr(t, "plugin_id", None) for t in (*self._base, *self._candidatas)
        }
        self._cambio = False
        # HU-AOS-20: títulos de lo que el cliente pidió y no cupo en la pila (solo este turno).
        self._sobrantes: list[str] = []
        # HU-AOS-09: args de cada acción que pidió confirmación (por hash: son los que firma el
        # botón) y resultados de las acciones de la etapa en el turno, para armar el resumen.
        self._pedidas: dict[str, tuple[str, dict[str, Any]]] = {}
        self._resultados: dict[str, list[Mapping[str, Any]]] = {}
        self.tarjeta = self._con_pista_sin_foco(tarjeta)

    # -- lo que ve el modelo
    @property
    def en_foco(self) -> bool:
        return self._foco is not None

    @property
    def foco_task_id(self) -> uuid.UUID | None:
        """Id de la tarea en foco al empezar el turno (`core_decisions.focus_task_id`, HU-AOS-15)."""
        return self._foco.fila.id if self.en_foco and self._foco is not None else None

    def herramientas(self) -> list[Any]:
        """Acciones a ofrecer: las de siempre sin foco; con foco, las de la etapa más las del core
        que el turno ya ofrecía (las declarativas del negocio no: fail-closed). Activo, además, los
        comandos del hilo que aplican al estado (HU-AOS-06)."""
        if self._foco is None:
            # Una tool declarativa del negocio con el nombre de un comando no se ofrece, ni las
            # puertas de los procedimientos disponibles: sin foco no hay camino de siempre para
            # lo que compromete (adenda 2026-10-12 de ADR-0113).
            ocultas = comandos.NOMBRES | self._puertas_sin_foco()
            salida = [t for t in self._base if t.name not in ocultas]
        elif _de_otro_agente(self._foco.fila):
            # HU-AOS-20: la tarea en foco la sigue otro agente (se retomó en este turno); el resto
            # del turno no se ofrecen sus acciones ni los comandos sobre ella.
            puertas = self._todas_las_puertas()
            return self._del_scope_y_del_agente(
                [t for t in self._base if t.name in self._core and t.name not in puertas]
            )
        else:
            permitidas = set(self._foco.stage.actions)
            salida = [t for t in self._candidatas if t.name in permitidas]
            nombres = {t.name for t in salida}
            # Una puerta del core (`sub_aplicar_cambio_plan`) solo se ofrece si es de la etapa.
            puertas = self._todas_las_puertas()
            salida += [t for t in self._base if t.name in self._core and t.name not in nombres and t.name not in puertas]
        return self._del_scope_y_del_agente(salida) + self.comandos()

    def _del_scope_y_del_agente(self, tools: list[Any]) -> list[Any]:
        """Fail-closed por scope y por agente con una release en el turno (HU-AOS-16)."""
        if self._packs is None and self._del_agente is None:
            return tools
        from core.kernel.oferta import ofrecidas_para_el_agente

        return ofrecidas_para_el_agente(
            tools,
            packs=self._packs,
            del_agente=self._del_agente,
            de_la_etapa=self._foco.stage.actions if self._foco is not None else (),
            comandos=comandos.NOMBRES,
        )

    def _fuera_del_agente(self, accion: str, etapa: Iterable[str]) -> bool:
        """¿La acción está fuera del scope de la release o de lo que el agente declara?"""
        if self._packs is None and self._del_agente is None:
            return False
        from core.kernel.oferta import permitida_para_el_agente

        if accion in self._plugin_de:
            plugin_id = self._plugin_de[accion]
        else:
            # No estaba en lo que armó el loop: su dueño sale del registro; si no existe, se niega.
            from core.mcp.host import mcp_host

            tool = mcp_host.get_tool(accion)
            if tool is None and accion not in comandos.NOMBRES:
                return True
            plugin_id = tool.plugin_id if tool is not None else CORE_OWNER
        return not permitida_para_el_agente(
            accion,
            plugin_id,
            packs=self._packs,
            del_agente=self._del_agente,
            de_la_etapa=etapa,
            comandos=comandos.NOMBRES,
        )

    # -- sin foco no hay camino de siempre (adenda 2026-10-12 de ADR-0113)
    def _todas_las_puertas(self) -> frozenset[str]:
        """Puertas de acción de los procedimientos disponibles del negocio (todos, no solo los
        candidatos: una tarea en pausa no abre el camino de siempre por otro lado)."""
        fuente = self._de_la_release if self._de_la_release is not None else self.procedimientos
        return frozenset().union(
            *(motor.acciones_de_puerta(p) | (motor.acciones_de_riesgo_alto(p) & self._core) for p in fuente.values())
        )

    def _liberadas(self, procedure_id: str | None) -> frozenset[str]:
        """Las puertas del procedimiento de una tarea sin gobierno (respaldo v2)."""
        fuente = self._de_la_release if self._de_la_release is not None else self.procedimientos
        proc = fuente.get(procedure_id) if procedure_id is not None else None
        return (
            motor.acciones_de_puerta(proc) | (motor.acciones_de_riesgo_alto(proc) & self._core)
            if proc is not None
            else frozenset()
        )

    def _puertas_sin_foco(self) -> frozenset[str]:
        """Lo que no se ofrece sin foco: todas las puertas menos las del procedimiento de una tarea
        activa sin gobierno (respaldo v2). Solo para la oferta y la pista: la decisión de
        `antes_de_accion` se relee bajo el lock."""
        return self._todas_las_puertas() - self._liberadas(self._sin_gobierno)

    def _con_pista_sin_foco(self, tarjeta: str) -> str:
        """La tarjeta más la pista de iniciar el recorrido: activo, sin foco (y sin tarea sin
        gobierno) y con candidatos. Nombra las puertas que el negocio tiene como tools. Si los
        rótulos fallan, la tarjeta queda como estaba (la negación en `antes_de_accion` es la
        garantía)."""
        if self._foco is not None or self._sin_gobierno is not None or not self._candidatos():
            return tarjeta
        from core.kernel.tarjeta import pista_sin_foco

        existentes = {t.name for t in (*self._base, *self._candidatas)}
        try:
            return pista_sin_foco(tarjeta, sorted(self._puertas_sin_foco() & existentes))
        except Exception as exc:
            log.warning("motor_pista_sin_foco_fallo", error=type(exc).__name__)
            return tarjeta

    async def _negar_sin_foco(self, s: AsyncSession, accion: str, h: str) -> Previo:
        """Sin foco (bajo el lock): una puerta de un procedimiento disponible se niega y la
        respuesta dice qué recorrido iniciar; salvo con una tarea activa sin gobierno (respaldo v2)."""
        filas = await state.tareas_abiertas(s, tenant_id=self.tenant_id, conversation_id=self.conversation_id)
        activa = next((f for f in filas if f.status == "active" and f.stack_position == 0), None)
        if activa is not None and accion in self._liberadas(activa.procedure_id):
            return Previo()
        abiertas = {f.procedure_id for f in filas}
        ids = [
            pid for pid, p in sorted(self.procedimientos.items())
            if pid not in abiertas and accion in motor.acciones_de_puerta(p)
        ]
        texto = (
            mensaje("sin_recorrido", accion=accion, procedimientos=", ".join(ids))
            if ids else mensaje("tarea_en_curso")
        )
        log.info("motor_puerta_sin_foco", accion=accion, candidatos=len(ids))
        return Previo(Decision({"error": texto}, "denied", h))

    # -- comandos del hilo como tools del LLM (HU-AOS-06)
    def _candidatos(self) -> list[Procedure]:
        """Procedimientos que se pueden iniciar: los disponibles sin una tarea abierta. Es la misma
        lista del enum de `iniciar_procedimiento` y la que comprueba el motor."""
        return [p for pid, p in sorted(self.procedimientos.items()) if pid not in self._abiertas]

    def _par_en_foco(self) -> tuple[Proyeccion, Procedure] | None:
        return (self._foco.tarea, self._foco.proc) if self._foco is not None else None

    def _destinos_de_handoff(self) -> list[str]:
        """Keys de los especialistas a los que se puede pasar la conversación (HU-AOS-19): con
        grafo, sin un handoff ya aceptado en el turno y que declaran las tareas abiertas."""
        if self._a2a is None:
            return []
        from core.kernel import decisions, handoff

        if decisions.handoff_pendiente():
            return []
        return handoff.destinos_para_el_modelo(handoff.destinos_de_handoff(self._a2a, self._abiertas_propias))

    def _comandos_aplicables(self) -> list[str]:
        from core.kernel import decisions

        # Con un handoff aceptado no se abren tareas nuevas: el destino podría no gobernarlas.
        candidatos = [] if decisions.handoff_pendiente() else self._candidatos()
        # HU-AOS-20: la tarea en foco de otro agente (retomada en este turno) no la gobierna este.
        de_otro = self._foco is not None and _de_otro_agente(self._foco.fila)
        return comandos.aplicables(
            foco=None if de_otro else self._par_en_foco(),
            candidatos=candidatos,
            destinos_de_handoff=self._destinos_de_handoff(),
            encargos=bool(self._oferta_encargos()),
            consultas=bool(self._oferta_consultas()),
        )

    def _oferta_encargos(self) -> list[tuple[str, Procedure]]:
        """(key del destino, procedimiento) que se pueden encargar (HU-AOS-19 parte 2)."""
        if self._a2a is None or self._foco is None:
            return []
        from core.kernel import colaboracion

        salida: list[tuple[str, Procedure]] = []
        for clave, destino in sorted(self._a2a.destinos("delegate").items()):
            publicados = self._a2a.procedimientos_por_agente.get(destino.instance_id, {})
            salida.extend(
                (clave, p) for p in colaboracion.encargables_de(destino, publicados).values()
                if not superficie.cierra_procedimiento(p.id)
            )
        return salida

    def _plugin_de_accion(self, accion: str) -> str | None:
        if accion in self._plugin_de:
            return self._plugin_de[accion]
        from core.mcp.host import mcp_host

        tool = mcp_host.get_tool(accion)
        return tool.plugin_id if tool is not None else None

    def _oferta_consultas(self) -> list[tuple[str, Any]]:
        """(key del destino, consulta) que se pueden hacer (HU-AOS-19 parte 2)."""
        if self._a2a is None:
            return []
        from core.kernel import colaboracion

        prohibidas = colaboracion.gobernadas_por_el_motor(self._a2a.procedimientos.values()) | self._confirmar_tambien
        salida: list[tuple[str, Any]] = []
        for clave, destino in sorted(self._a2a.destinos("query").items()):
            consultas = colaboracion.consultas_de(
                destino, prohibidas=prohibidas, packs=self._a2a.packs, plugin_de=self._plugin_de_accion,
                es_lectura=_es_lectura,
            )
            salida.extend((clave, c) for _i, c in sorted(consultas.items()))
        return salida

    def comandos(self) -> list[Any]:
        """Los comandos que aplican al estado, como `MCPTool`."""
        nombres = self._comandos_aplicables()
        if not nombres:
            return []
        candidatos = self._candidatos()
        if nombres[0] == comandos.INICIAR:
            log.info("motor_candidatos_de_inicio", cantidad=len(candidatos))
        return comandos.herramientas(
            nombres,
            foco=self._par_en_foco(),
            candidatos=candidatos,
            destinos_de_handoff=self._destinos_de_handoff(),
            oferta_encargos=self._oferta_encargos() if comandos.ENCARGAR in nombres else (),
            oferta_consultas=self._oferta_consultas() if comandos.CONSULTAR in nombres else (),
            opciones=self._opciones,
            al_iniciar=self._al_iniciar,
        )

    async def cargar_datos_de_inicio(self) -> None:
        """Lee los datos que se pueden dar al abrir un recorrido. Con una tarea en foco no hay nada que abrir."""
        self._al_iniciar = {}
        if self._foco is not None:
            return
        self._al_iniciar = await opciones_al_iniciar(
            self._candidatos()[: comandos.MAX_CANDIDATOS], self._ctx_resolver, self._permitidos, self._cache_de_opciones
        )

    def _ctx_resolver(self) -> Any:
        return _contexto_de_herramienta(
            self.conversation_id, self.customer_id, self.channel, f"{self.conversation_id}:resolver"
        )

    def _ctx_requisitos(self) -> Any:
        return _contexto_de_herramienta(
            self.conversation_id, self.customer_id, self.channel, f"{self.conversation_id}:requisitos",
            en_prueba=self.en_prueba,
        )

    def afirmaciones(self) -> list[Any]:
        """Las `claims` con frases de los procedimientos disponibles, compiladas a `Afirmacion`
        para el verificador (ADR-0119, HU-AOS-07). Se respaldan con las acciones del turno y con el estado de las
        tareas (los datos que declara cada `claim`)."""
        from core.kernel.procedures.afirmaciones import compilar_afirmaciones

        salida: list[Any] = []
        for _pid, proc in sorted(self.procedimientos.items()):
            try:
                salida.extend(compilar_afirmaciones(proc))
            except Exception as exc:
                log.warning("motor_afirmaciones_fallo", procedure_id=proc.id, error=type(exc).__name__)
        return salida

    @property
    def tarjeta_para_la_accion(self) -> str:
        """La tarjeta que acompaña el resultado de la acción que cambió la etapa. "" si la tarea en foco la sigue otro
        agente (una pausada que se retomó): sus datos no se repiten en el hilo de este."""
        return "" if self._foco is not None and _de_otro_agente(self._foco.fila) else self.tarjeta

    def aviso_sin_abrir(self, accion: str) -> str:
        """Lo que acompaña el resultado de una consulta que es el primer paso de un recorrido sin abrir: si el cliente ya
        lo pidió, se abre en vez de ofrecérselo. Solo los recorridos que guardan al abrir lo que el cliente ya eligió. ""
        si no aplica. Nunca lanza."""
        try:
            if self._foco is not None or self._sin_gobierno is not None or not self._al_iniciar:
                return ""
            if comandos.INICIAR not in self._comandos_aplicables():
                return ""
            ids = [
                p.id for p in self._candidatos()[: comandos.MAX_CANDIDATOS]
                if p.stages and accion in p.stages[0].actions
                and self._al_iniciar.keys() & datos_al_iniciar(p, self._permitidos).keys()
            ]
            return mensaje("recorrido_sin_abrir", procedimientos=", ".join(ids)) if ids else ""
        except Exception as exc:
            log.warning("motor_aviso_sin_abrir_fallo", error=type(exc).__name__)
            return ""

    async def aviso_dentro_de_otro(self) -> str:
        """Lo que acompaña el último resultado si un dato guardado en ESTE turno puede traer adentro uno que falta. "" si no
        aplica. Nunca lanza."""
        try:
            # Sin tarjeta falló la relectura: el foco puede ser de una tarea que ya se cerró.
            if self._foco is None or not self.tarjeta or not self.datos_fijados:
                return ""
            pares = await datos_dentro_de_otros(
                self._foco, self._ctx_requisitos, self._permitidos, self._cache_de_dentro
            )
            rotulos, vals = rotulos_de(self._foco.proc), motor.valores(self._foco.tarea)
            return " ".join(
                mensaje(
                    "dato_dentro_de_otro", guardado=escapar(rotulos.get(en) or en), valor=escapar(vals[en]),
                    rotulo=escapar(rotulos.get(n) or n), dato=n,
                )
                for n, en in pares if en in self.datos_fijados
            )
        except Exception as exc:
            log.warning("motor_aviso_dentro_de_otro_fallo", error=type(exc).__name__)
            return ""

    async def aviso_de_datos_anteriores(self) -> str:
        """Lo que acompaña el último resultado si este recorrido va a pedir datos personales que el cliente ya dio en el
        anterior de este tramo de la conversación (adenda 2027-01-01 b de ADR-0113). Solo los que exige la acción por
        confirmar (`register_requisitos`) o la etapa. No escribe nada: los guarda el modelo. "" si no aplica. Nunca lanza."""
        try:
            foco = self._foco
            if foco is None or not self.tarjeta or self._intento_guardar or _de_otro_agente(foco.fila):
                return ""
            # En el primer paso todavía se elige qué se pide: los datos personales van después.
            if _accion_con_requisitos(foco.proc) is None or foco.stage.id == foco.proc.stages[0].id:
                return ""
            de_la_etapa = motor.siguientes_datos(foco.proc, foco.stage, foco.tarea)
            exigidos = await datos_que_exige_la_accion(foco, self._ctx_requisitos, self._permitidos)
            escribibles = comandos.escribibles(foco.proc)
            pedir = [
                n for n in dict.fromkeys((*de_la_etapa, *exigidos))
                if n in escribibles and foco.proc.slots[n].dataClass == "pii"
            ]
            if not pedir:
                return ""
            antes = await _datos_del_recorrido_anterior(
                self.tenant_id, self.conversation_id, self.customer_id, foco.proc.id, foco.fila.owner_instance_id
            )
            rotulos = rotulos_de(foco.proc)
            datos = ", ".join(
                f"{escapar(rotulos.get(n) or n)} ({n}): {escapar(antes[n])}" for n in pedir
                # Más largo saldría cortado, y el modelo guardaría el dato incompleto.
                if n in antes and len(str(antes[n])) <= MAX_VALOR_CHARS
            )
            return mensaje("datos_del_anterior", datos=datos) if datos else ""
        except Exception as exc:
            log.warning("motor_aviso_de_datos_anteriores_fallo", error=type(exc).__name__)
            return ""

    async def aviso_sin_guardar(self) -> str:
        """Lo que se le dice al modelo si va a responder sin guardar nada mientras un dato espera el «sí» del cliente y
        el pedido todavía exige otros: con esa espera la tarjeta ya no los pide, y el modelo preguntaba «¿están
        correctos?» en vez de guardarlos (adenda 2026-12-29 de ADR-0113). "" si no aplica. Nunca lanza."""
        from core.kernel.procedures.clasificador import es_asentimiento

        try:
            foco = self._foco
            pendiente = foco.tarea.pending_confirmation if foco is not None else None
            if foco is None or _de_otro_agente(foco.fila) or not pendiente or pendiente.get("kind") != "slot":
                return ""
            if int(pendiente.get("seq") or 0) > self._seq_al_empezar.get(foco.fila.id, 0):
                return ""  # pedida en este turno: sale el mensaje del kernel
            if self.por_boton or not self.texto_cliente.strip() or es_asentimiento(self.texto_cliente):
                return ""
            faltan = await datos_que_exige_la_accion(foco, self._ctx_requisitos, self._permitidos)
            if not faltan:
                return ""
            rotulos = rotulos_de(foco.proc)
            log.info("motor_aviso_sin_guardar", procedure_id=foco.proc.id, etapa=foco.stage.id, faltan=len(faltan))
            return mensaje("datos_sin_guardar", datos=", ".join(f"{escapar(rotulos.get(n) or n)} ({n})" for n in faltan))
        except Exception as exc:
            log.warning("motor_aviso_sin_guardar_fallo", error=type(exc).__name__)
            return ""

    def aviso_de_resumen_propio(self, respuesta: str) -> str:
        """Lo que se le dice al modelo si va a responder con una copia del resumen del sistema sin un recorrido abierto: el
        cliente confirmaría algo que no existe (adenda 2027-01-01 de ADR-0113). "" si no aplica. Nunca lanza."""
        from core.kernel.confirmacion import imita_resumen

        try:
            if self._foco is not None or self._sin_gobierno is not None or not imita_resumen(respuesta):
                return ""
            if self._foco_al_empezar:
                return ""  # el recorrido se cerró en este turno: lo que resume ya se hizo
            if comandos.INICIAR not in self._comandos_aplicables():
                return ""
            ids = [p.id for p in self._candidatos()[: comandos.MAX_CANDIDATOS]]
            return mensaje("resumen_sin_recorrido", procedimientos=", ".join(ids))
        except Exception as exc:
            log.warning("motor_aviso_de_resumen_propio_fallo", error=type(exc).__name__)
            return ""

    def es_comando(self, nombre: str) -> bool:
        """¿Lo despacha el motor? Solo los nombres reservados de los comandos."""
        return nombre in comandos.NOMBRES

    async def ejecutar_comando(self, nombre: str, args: Mapping[str, Any]) -> dict[str, Any]:
        """Aplica un comando del modelo y devuelve el `CommandResult` del design (§5.2): `ok`, la
        tarjeta actualizada, los errores en lenguaje claro y las acciones de la etapa vigente.

        Un comando que no aplica al estado actual (no se ofreció o el estado cambió en el lote) o
        con argumentos fuera del schema no se aplica. Nunca lanza."""
        if nombre == comandos.ACTUALIZAR and self._foco is not None and isinstance(slots := args.get("slots"), Mapping):
            definidos = self._foco.proc.slots
            self._intento_guardar |= any(n in definidos and definidos[n].dataClass == "pii" for n in slots)
        try:
            error = comandos.argumentos_invalidos(nombre, args)
            if error is None and nombre not in self._comandos_aplicables():
                error = comandos.texto("comando_no_disponible", comando=nombre)
            if error is not None:
                r = ResultadoComando(False, [error])
            else:
                r = await self.aplicar_comando(nombre, args)
        except Exception as exc:
            log.warning("motor_comando_fallo", comando=nombre, error=type(exc).__name__)
            r = ResultadoComando(False, [mensaje("error_interno")])
        await self._releer_seguro()
        salida = {
            "ok": r.ok,
            "state_card": self.tarjeta,
            "errors": list(r.errores),
            "allowed_actions": self._acciones(),
        }
        if r.aviso:
            salida["notice"] = r.aviso
        if r.resultado is not None:
            salida["result"] = r.resultado
        return salida

    # -- antes y después de cada acción
    async def antes_de_accion(self, accion: str, args: dict[str, Any]) -> Previo:
        """Decide con la proyección leída bajo lock (nunca con la del inicio del turno)."""
        # Una puerta de un procedimiento se decide siempre bajo el lock, aunque sea del core
        # (`sub_aplicar_cambio_plan`): sin foco se niega salvo el respaldo v2 (releído aquí, nunca
        # el del inicio del turno) y con foco sigue la etapa. Las demás del core pasan como siempre.
        puerta = accion in self._todas_las_puertas()
        if accion in self._core and not puerta:
            return Previo()
        h = motor.hash_args(args)
        try:
            async with _con_lock(self.tenant_id, self.conversation_id) as s:
                foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
                if foco is not None and _de_otro_agente(foco.fila):
                    # HU-AOS-20: la tarea en foco la sigue otro agente: sus acciones no corren aquí.
                    log.info("motor_accion_de_tarea_de_otro_agente", accion=accion)
                    return Previo(Decision({"error": mensaje("fuera_del_agente", accion=accion)}, "denied", h))
                etapa = foco.stage.actions if foco is not None else ()
                if self._fuera_del_agente(accion, etapa):
                    # Fail-closed por agente y por scope (ADR-0118 §3): no la ofrece y no corre.
                    log.info("motor_accion_fuera_del_agente", accion=accion)
                    return Previo(Decision({"error": mensaje("fuera_del_agente", accion=accion)}, "denied", h))
                if foco is None:
                    return await self._negar_sin_foco(s, accion, h) if puerta else Previo()
                if accion not in foco.stage.actions:
                    return Previo(Decision({"error": _fuera_de_etapa(foco, accion)}, "denied", h))
                # Argumentos ligados a los datos de la tarea (HU-AOS-07): la cotización vigente, el
                # plan elegido, la dirección confirmada. Lo distinto se niega (salvo que el resolver
                # del dato lo lleve al mismo valor: un SKU por el uuid de la variante).
                args, distinto = await self._ligar(foco, accion, args)
                h = motor.hash_args(args)
                if distinto is not None:
                    return Previo(Decision({"error": mensaje("argumento_ligado", dato=distinto)}, "denied", h))
                gobernada = Previo(task_id=foco.fila.id, stage=foco.stage.id, args=args)
                if motor.requiere_confirmacion(foco.stage, accion) or accion in self._confirmar_tambien:
                    eventos = await _eventos(s, foco)
                    if not motor.accion_confirmada(eventos, accion, h):
                        # El cliente ya confirmó esta acción con otros args (el modelo reescribió
                        # el título o el detalle al volver a llamarla, Estudio Aurora 2026-11-19):
                        # se ejecuta lo que el cliente vio, no se le pide confirmar otra vez.
                        firmados = await self._args_confirmados(s, foco, eventos, accion)
                        if firmados is not None:
                            args, h = firmados
                            gobernada.args = args
                            gobernada.con_lo_confirmado = True
                    if not motor.accion_confirmada(eventos, accion, h):
                        # Adenda 2026-12-22: lo que el servidor va a exigir después del sí se pide antes del resumen.
                        falta = await self._requisitos_que_faltan(foco, accion, args)
                        if falta is not None:
                            log.info("motor_requisitos_sin_cumplir", accion=accion, etapa=foco.stage.id)
                            return Previo(Decision(falta, "denied", h))
                    # HU-AOS-07: con resumen del pack, la confirmación vale para ESE resumen (el
                    # total leído del estado): si cambió con los mismos args, se pide otra vez.
                    huella = await self._huella_del_pack(foco, accion, args)
                    if huella == "":
                        # El pack no arma un resumen con estos argumentos: pedir el sí sería un
                        # bucle. No se registra petición; el modelo lee el error y corrige.
                        log.info("motor_resumen_rechazado", accion=accion, etapa=foco.stage.id)
                        return Previo(Decision({"error": mensaje("resumen_rechazado", accion=accion)}, "denied", h))
                    confirmada = motor.accion_confirmada(eventos, accion, h) and (
                        huella is None or (huella != "" and huella == motor.huella_pedida(eventos, accion, h))
                    )
                    if not confirmada:
                        pendiente = foco.tarea.pending_confirmation or {}
                        peticion = _evento_por_seq(eventos, pendiente.get("seq"))
                        misma = (
                            pendiente.get("kind") == "action"
                            and pendiente.get("name") == accion
                            and peticion is not None
                            and peticion.data.get("args_hash") == h
                            and (peticion.data.get("resumen") or None) == (huella or None)
                            and not motor.accion_confirmada(eventos, accion, h)
                        )
                        if misma and int(pendiente.get("seq") or 0) <= self._seq_al_empezar.get(foco.fila.id, 0):
                            # Adenda 2026-10-12: una petición de un turno anterior que el cliente ya
                            # tuvo para contestar (vencida) se vuelve a pedir, así sale otra vez el
                            # mensaje del kernel y el "confirmo" siguiente vale. La del turno
                            # inmediatamente anterior sigue sirviendo (acción → confirmar_tarea →
                            # acción).
                            respondido = await _ultimo_inbound_respondido(s, self.tenant_id, self.conversation_id)
                            misma = _fresca(peticion, respondido)
                        if not misma:
                            datos_peticion: dict[str, Any] = {"target": {"kind": "action", "name": accion}, "args_hash": h}
                            if huella:
                                datos_peticion["resumen"] = huella
                            await _registrar(s, foco.fila, "confirmation_requested", datos_peticion, "kernel")
                        self._pedidas[h] = (accion, dict(args))  # el resumen de la confirmación (HU-AOS-09)
                        await _guardar_args_pedidos(s, foco, accion, h, args)
                        gobernada.decision = Decision(
                            {"status": "confirmation_required", "message": mensaje("confirmacion_requerida", accion=accion)},
                            "confirmation_required",
                            h,
                        )
                        return gobernada
                if (
                    motor.fallos_de_accion_en_el_turno(await _eventos(s, foco), accion, turno_vigente.turno_id())
                    >= motor.MAX_FALLOS_DE_ACCION_POR_TURNO
                ):
                    # Sigue fallando igual en este turno: no se ejecuta otra vez. El modelo explica lo que faltó
                    # (el error de la acción lo trae) y espera al cliente en vez de agotar el tope y escalar.
                    log.info("motor_accion_repetida_sin_exito", accion=accion)
                    return Previo(Decision({"error": mensaje("accion_repetida", accion=accion)}, "denied", h))
                await _registrar(s, foco.fila, "action_requested", {"action": accion, "args_hash": h}, "llm")
                await _borrar_args_pedidos(s, foco, accion)
            return gobernada
        except Exception as exc:
            log.warning("motor_antes_de_accion_fallo", accion=accion, error=type(exc).__name__)
            return Previo(Decision({"error": mensaje("error_interno")}, "denied", h))

    async def _args_confirmados(
        self, s: AsyncSession, foco: _Foco, eventos: Sequence[Evento], accion: str
    ) -> tuple[dict[str, Any], str] | None:
        """(args, hash) que el cliente confirmó para esta acción, si siguen valiendo: el `confirmed`
        vigente, los args guardados al pedirlo con ese mismo hash y, ligados otra vez a los datos de
        la tarea, el mismo hash (si un dato cambió, se pide otra vez como siempre). Bajo el lock."""
        firmado = motor.hash_confirmado(eventos, accion)
        if not firmado:
            return None
        guardado = await _leer_args_pedidos(s, foco)
        if (
            not isinstance(guardado, Mapping)
            or guardado.get("task_id") != str(foco.fila.id)
            or guardado.get("action") != accion
            or guardado.get("args_hash") != firmado
            or not isinstance(guardado.get("args"), Mapping)
            or motor.hash_args(guardado["args"]) != firmado
        ):
            return None
        ligados, distinto = await self._ligar(foco, accion, dict(guardado["args"]))
        if distinto is not None or motor.hash_args(ligados) != firmado:
            return None
        log.info("motor_accion_con_args_confirmados", accion=accion)
        return ligados, firmado

    async def _ligar(self, foco: _Foco, accion: str, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """(argumentos efectivos, nombre del primer dato distinto o None). Bajo el lock."""
        from core.mcp.host import mcp_host

        herramienta = mcp_host.get_tool(accion)
        esquema = (herramienta.parameters if herramienta is not None else {}) or {}
        ligadura = motor.ligar_argumentos(foco.proc, foco.tarea, esquema, args)
        efectivos = ligadura.args
        vals = motor.valores(foco.tarea)
        if ligadura.distintos:
            try:
                async with asyncio.timeout(_PRESUPUESTO_RESOLVERS_S):  # corren con la conversación bloqueada
                    return await self._normalizar_distintos(foco, ligadura.distintos, efectivos, vals)
            except TimeoutError:
                return efectivos, ligadura.distintos[0].dato
        return efectivos, None

    async def _normalizar_distintos(
        self, foco: _Foco, distintos: Sequence[motor.Distinto], efectivos: dict[str, Any], vals: Mapping[str, Any]
    ) -> tuple[dict[str, Any], str | None]:
        for d in distintos:
            slot = foco.proc.slots[d.dato]
            if slot.resolver is None:
                return efectivos, d.dato
            ctx = _contexto_de_herramienta(
                self.conversation_id, self.customer_id, self.channel, f"{self.conversation_id}:resolver"
            )
            v, error = await _validar_dato(foco.proc, d.dato, slot, d.valor, ctx, dict(vals), self._permitidos)
            if error is not None or v != vals.get(d.dato):
                return efectivos, d.dato
            destino = efectivos if d.padre is None else efectivos[d.padre]
            destino[d.dato] = vals[d.dato]
        return efectivos, None

    async def tras_accion(
        self, accion: str, args: dict[str, Any], resultado: dict[str, Any], previo: Previo | None = None
    ) -> dict[str, Any]:
        """Registra el resultado en la tarea que autorizó la acción, fija los datos del servidor y
        avanza. Nunca lanza."""
        if previo is None or not previo.gobernada:
            return resultado
        escalar = False
        task_id: uuid.UUID | None = None
        try:
            async with _con_lock(self.tenant_id, self.conversation_id) as s:
                foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
                if foco is None or foco.fila.id != previo.task_id or foco.stage.id != previo.stage:
                    # La tarea cerró o cambió de etapa mientras corría la acción: el resultado no
                    # se anota en otra tarea.
                    log.warning("motor_resultado_sin_su_tarea", accion=accion)
                    return resultado
                task_id = foco.fila.id
                ok = not (isinstance(resultado, dict) and resultado.get("error"))
                if ok and isinstance(resultado, Mapping):
                    self._resultados.setdefault(accion, []).append(resultado)  # montos del resumen (HU-AOS-09)
                data: dict[str, Any] = {"action": accion}
                if ok:
                    candidatos = motor.candidatos_de_resultado(foco.proc, accion, resultado)
                    if candidatos:
                        data["candidates"] = candidatos
                await _registrar(s, foco.fila, "action_succeeded" if ok else "action_failed", data, "tool")
                if ok:
                    await self._datos_de_accion(s, foco, accion, resultado)
                recovery = foco.proc.recovery
                if not ok and recovery is not None and recovery.actionError == "relevo_humano":
                    await _registrar(s, foco.fila, "escalated", {"reason": "action_error"}, "kernel")
                    escalar = True
        except Exception as exc:
            log.warning("motor_tras_accion_fallo", accion=accion, error=type(exc).__name__)
            return resultado
        if escalar:
            return {**resultado, "escalate": True}
        if task_id is not None:
            await self._avanzar_seguro(task_id)
        if previo.con_lo_confirmado and isinstance(resultado, dict):
            return {**resultado, "notice": mensaje("accion_con_lo_confirmado", accion=accion)}
        return resultado

    async def _datos_de_accion(self, s: AsyncSession, foco: _Foco, accion: str, resultado: Mapping[str, Any]) -> None:
        """Datos con `setBy: action:<acción>`: el nombre del dato es la clave del resultado. Si uno
        cambia de valor (una cotización nueva), lo que dependía del viejo se invalida."""
        cambiados: dict[str, int] = {}
        escritos: set[str] = set()
        vals = motor.valores(foco.tarea)
        ajenos = [
            n for n, slot in foco.proc.slots.items()
            if slot.setBy != f"action:{accion}" and vals.get(n) is not None and resultado.get(n) is not None
            and not motor.mismo_valor(slot, vals[n], resultado[n])
        ]
        if ajenos:
            # El resultado es de otro objeto que el de la tarea (el link de otro pedido): sus
            # datos no se toman.
            log.warning("motor_resultado_de_otro_objeto", procedure_id=foco.proc.id, accion=accion, datos=ajenos[:5])
            return
        for nombre, slot in foco.proc.slots.items():
            if slot.setBy != f"action:{accion}" or resultado.get(nombre) is None:
                continue
            valor, rechazo = motor.validar_valor(slot, resultado[nombre])
            if rechazo is not None:
                log.warning("motor_dato_de_accion_invalido", procedure_id=foco.proc.id, dato=nombre, codigo=rechazo.codigo)
                continue
            previo = _previo(foco.tarea, nombre, valor)
            try:
                fila = await _registrar(
                    s, foco.fila, "slot_set",
                    {"slot": nombre, "value": valor, "source": f"action:{accion}", "data_class": slot.dataClass},
                    "tool",
                )
            except state.TransicionInvalida:
                log.warning("motor_dato_de_accion_rechazado", procedure_id=foco.proc.id, dato=nombre)
                continue
            escritos.add(nombre)
            if previo is not None:
                cambiados[nombre] = previo
            foco = _Foco(fila=fila, tarea=state.proyeccion_de(fila), proc=foco.proc, stage=foco.stage)
        if cambiados:
            await self._tras_cambio(s, foco, cambiados, escritos)

    async def _tras_cambio(
        self, s: AsyncSession, foco: _Foco, cambiados: Mapping[str, int], escritos: set[str]
    ) -> _Foco:
        """Un dato cambió de valor (HU-AOS-07): se borran los datos que una acción fijó con el valor
        viejo y, si una etapa anterior ya no cumple sus datos, la tarea vuelve a ella. Único punto
        para los tres caminos de escritura (comando, botón y resultado de una acción)."""
        foco = await _invalidar_y_retroceder(s, foco, cambiados, escritos)
        self._cambio = True
        return foco

    async def tras_lote(self) -> bool:
        """Al terminar un lote de acciones: dice si cambiaron las acciones a ofrecer (la etapa o el foco cambiaron en el lote)."""
        if not self._cambio:
            return False
        self._cambio = False
        await self._releer_seguro()
        return True

    async def _releer_seguro(self) -> bool:
        """Relee el foco, las tareas abiertas y la tarjeta (lo que ofrece la vuelta siguiente y lo
        que devuelve un comando). No toca `_cambio`: el loop recalcula las tools con `tras_lote`.
        False si la lectura falló: la tarjeta queda vacía (nunca la de antes del cambio)."""
        try:
            from core.db.session import get_session

            async with get_session() as s:
                filas = await state.tareas_abiertas(s, tenant_id=self.tenant_id, conversation_id=self.conversation_id)
                self._abiertas = frozenset(f.procedure_id for f in filas)
                self._abiertas_propias = _propias(filas)
                self._foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
            self._sin_gobierno = _sin_gobierno(filas, self._foco)
            self._opciones = await opciones_vigentes(
                self._foco, self._ctx_resolver, self._permitidos, self._cache_de_opciones
            )
            tambien = await requisitos_adelantados(
                self._foco, self._ctx_requisitos, self._permitidos, self._cache_de_requisitos
            )
            await self.cargar_datos_de_inicio()
            self.tarjeta = self._con_pista_sin_foco(_tarjeta(filas, self._sobrantes, self._opciones, tambien))
            return True
        except Exception as exc:
            log.warning("motor_releer_foco_fallo", error=type(exc).__name__)
            self.tarjeta = ""
            self._opciones = {}
            self._al_iniciar = {}
            self._sin_gobierno = None  # fail-closed: las puertas siguen ocultas
            return False

    async def instantaneas(self) -> list[dict[str, Any]] | None:
        """Estado de las tareas para el verificador (ADR-0119, HU-AOS-06), o None si la lectura
        falla (el verificador sigue como sin estado)."""
        try:
            from core.db.session import get_session

            async with get_session() as s:
                return await instantaneas_de_tareas(s, self.tenant_id, self.conversation_id, self._permitidos)
        except Exception as exc:
            log.warning("motor_instantaneas_fallo", error=type(exc).__name__)
            return None

    # -- avance de etapa
    async def _avanzar_seguro(self, task_id: uuid.UUID) -> None:
        try:
            await self._avanzar(task_id)
        except Exception as exc:
            log.warning("motor_avanzar_fallo", task_id=str(task_id), error=type(exc).__name__)
        try:
            await self._pedir_dato_debido(task_id)
        except Exception as exc:
            log.warning("motor_pedir_dato_fallo", task_id=str(task_id), error=type(exc).__name__)

    async def _pedir_dato_debido(self, task_id: uuid.UUID) -> None:
        """Punto de reposo (adenda 2026-10-12 de ADR-0113): si lo único que le falta a la etapa
        vigente es que el cliente confirme un dato y no hay otra confirmación pendiente, el kernel
        la pide (`confirmation_requested` de tipo dato). Así ninguna confirmación que exige la
        salida queda sin pedir: ni la que venció con un cambio de etapa (`stage_entered` vacía la
        pendiente) ni la de un dato que llegó por otro camino. Sale el mensaje del kernel al
        cerrar el turno (`confirmacion_del_turno`)."""
        async with _con_lock(self.tenant_id, self.conversation_id) as s:
            foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
            if foco is None or foco.fila.id != task_id:
                return
            nombre = motor.dato_por_confirmar(foco.proc, foco.stage, foco.tarea)
            if nombre is None:
                return
            await _registrar(s, foco.fila, "confirmation_requested", {"target": {"kind": "slot", "name": nombre}}, "kernel")
            self._cambio = True
            log.info("motor_dato_por_confirmar", procedure_id=foco.proc.id, etapa=foco.stage.id)

    # -- al empezar el turno (adenda 2026-10-12 de ADR-0113)
    async def al_empezar_turno(self) -> None:
        """Confirmaciones de DATOS al empezar el turno, antes de que el modelo vea la tarjeta.

        - Pendiente de un dato pedida en el turno inmediatamente anterior y el cliente asiente
          ("sí", "ok", "sí, el correo está bien"): el kernel la confirma (la evidencia la pone el
          kernel, como el botón) y la tarea avanza.
        - Pendiente de un dato vencida y el cliente asiente: se vuelve a pedir (sale el mensaje del
          kernel; un sí a una pregunta vieja no vale).
        - Sin pendiente y con un dato que es lo único que bloquea la etapa (una tarea que quedó
          así, p. ej. por un dato que llegó con un botón): se pide.

        - Pendiente de una acción o una etapa y el cliente contesta «sí» a secas al resumen del
          kernel: la confirma el kernel, como el toque del botón (adenda 2026-12-22 de ADR-0113).
          La confirmación explícita («Sí, confirmo») sigue entrando por `confirmar_tarea`.

        - Pendiente de una acción y el cliente dice que no: la petición se anula, así el botón de ese
          resumen deja de valer aunque el modelo no llame `cancelar_tarea` (adenda 2026-12-31).

        Sin nada de eso en la
        proyección que ya se leyó, no toca la base. Best-effort: un fallo se loguea y el turno sigue.

        Antes, una regla `start` del router (HU-AOS-17) inicia su procedimiento por `_iniciar`
        (salud del pack, una sola tarea en foco), después de las políticas del turno."""
        await self._iniciar_por_regla()
        if self._foco is None:
            return
        tarea, proc, stage = self._foco.tarea, self._foco.proc, self._foco.stage
        pendiente = tarea.pending_confirmation
        de_dato = isinstance(pendiente, Mapping) and pendiente.get("kind") == "slot"
        de_accion = isinstance(pendiente, Mapping) and pendiente.get("kind") in ("action", "stage")
        si_directo = de_accion and es_si_directo(self.texto_cliente)
        puede_rechazar = de_accion and rechaza_lo_pedido(self.texto_cliente, directo=True)
        if not de_dato and not si_directo and not puede_rechazar and motor.dato_por_confirmar(proc, stage, tarea) is None:
            return
        task_id = self._foco.fila.id
        try:
            confirmo = await self._confirmaciones_al_empezar(task_id)
            if confirmo:
                await self._avanzar_seguro(task_id)
            await self._releer_seguro()
        except Exception as exc:
            log.warning("motor_al_empezar_fallo", error=type(exc).__name__)

    async def _iniciar_por_regla(self) -> None:
        from core.shared import release_vigente

        inicio = release_vigente.tomar_inicio()
        if inicio is None:
            return
        if inicio.pila:
            try:
                await self._abrir_pila(inicio)
            except Exception as exc:
                log.warning("motor_pila_fallo", error=type(exc).__name__)
            return
        procedure_id = inicio.start
        if procedure_id is None or self._foco is not None:
            return
        # Defensa en profundidad: solo un procedimiento que el agente del turno declara.
        del_agente = release_vigente.procedimientos_del_agente()
        if del_agente is not None and procedure_id not in del_agente:
            log.warning("motor_inicio_por_regla_ajeno", procedure_id=procedure_id)
            return
        try:
            resultado = await self._iniciar(procedure_id)
        except Exception as exc:
            log.warning("motor_inicio_por_regla_fallo", error=type(exc).__name__)
            return
        log.info("motor_inicio_por_regla", procedure_id=procedure_id, ok=resultado.ok)

    async def _abrir_pila(self, inicio: Any) -> None:
        """La pila de tareas del Coordinador (adenda HU-AOS-20 de ADR-0116), en UNA transacción con
        la conversación bloqueada: relee las tareas abiertas y recalcula qué va en foco (el `start`,
        si no hay foco), qué va en pausa (con el dueño que eligió el router: el especialista que
        declara el procedimiento, sin la guarda de «solo los del agente del turno», decisión e),
        qué ya está abierto y qué no cabe en `maxStack` (sobrantes, a la tarjeta)."""
        from core.kernel import decisions
        from core.shared import release_vigente

        if decisions.handoff_pendiente():
            return
        arts = release_vigente.vigente()
        por_agente = (arts.procedimientos_por_agente if arts is not None else None) or {}
        inicial: Procedure | None = None
        if inicio.start is not None:
            del_agente = release_vigente.procedimientos_del_agente()
            if del_agente is None or inicio.start in del_agente:
                inicial = self.procedimientos.get(inicio.start)
            if inicial is not None and not await self._sigue_sano(inicial):
                inicial = None
        en_pausa: list[tuple[Procedure, uuid.UUID | None]] = []
        for pid, dueno in inicio.pila:
            proc = (por_agente.get(dueno) or {}).get(pid) if dueno is not None else None
            if proc is None or superficie.cierra_procedimiento(pid) or not await self._sigue_sano(proc):
                log.info("motor_pila_no_disponible", procedure_id=pid)
                continue
            en_pausa.append((proc, dueno))
        sobrantes: list[str] = []
        en_foco: uuid.UUID | None = None
        async with _con_lock(self.tenant_id, self.conversation_id) as s:
            abiertas = await state.tareas_abiertas(s, tenant_id=self.tenant_id, conversation_id=self.conversation_id)
            ya = {f.procedure_id for f in abiertas}
            cuantas = len(abiertas)
            con_foco = any(f.status == "active" and f.stack_position == 0 for f in abiertas)
            posicion = max((f.stack_position for f in abiertas), default=0)
            comunes = {
                "tenant_id": self.tenant_id, "conversation_id": self.conversation_id, "actor": "kernel",
                "turn_id": turno_vigente.turno_id(),
            }
            if inicial is not None and not con_foco and inicial.id not in ya and cuantas < inicio.max_stack:
                fila = await state.iniciar(
                    s, procedure_id=inicial.id, procedure_version=inicial.version, stage=inicial.stages[0].id,
                    owner_instance_id=_agente_del_turno_id(), **comunes,
                )
                en_foco = fila.id
                ya.add(inicial.id)
                cuantas += 1
            for proc, dueno in en_pausa:
                if proc.id in ya:
                    continue
                if cuantas >= inicio.max_stack:
                    sobrantes.append(proc.title or proc.id)
                    continue
                posicion += 1
                await state.iniciar(
                    s, procedure_id=proc.id, procedure_version=proc.version, stage=proc.stages[0].id,
                    stack_position=posicion, owner_instance_id=dueno, **comunes,
                )
                ya.add(proc.id)
                cuantas += 1
        self._sobrantes = sobrantes
        log.info("motor_pila", en_foco=en_foco is not None, sobrantes=len(sobrantes))
        if en_foco is not None:
            self._seq_al_empezar[en_foco] = 1
            await self._terminar_comando(en_foco)
        else:
            self._cambio = True
            await self._releer_seguro()

    async def _confirmaciones_al_empezar(self, task_id: uuid.UUID) -> bool:
        """True si confirmó lo pendiente. Todo se relee bajo el lock (el botón del consumer compite)."""
        async with _con_lock(self.tenant_id, self.conversation_id) as s:
            foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
            if foco is None or foco.fila.id != task_id:
                return False
            pendiente = foco.tarea.pending_confirmation
            if pendiente is None:
                nombre = motor.dato_por_confirmar(foco.proc, foco.stage, foco.tarea)
                if nombre is not None:
                    await _registrar(s, foco.fila, "confirmation_requested", {"target": {"kind": "slot", "name": nombre}}, "kernel")
                    log.info("motor_dato_por_confirmar", procedure_id=foco.proc.id, etapa=foco.stage.id)
                return False
            if pendiente.get("kind") != "slot":
                if await self._no_al_resumen(s, foco, pendiente):
                    return False
                return await self._si_al_resumen(s, foco, pendiente)
            slot = foco.proc.slots.get(str(pendiente.get("name") or ""))
            clase = slot.dataClass if slot is not None else "payment"
            if not confirmacion_suficiente(self.texto_cliente, kind="slot", data_class=clase):
                return False  # el cliente dijo otra cosa: el modelo responde (o corrige el dato)
            peticion = _evento_por_seq(await _eventos(s, foco), pendiente.get("seq"))
            if not await _contesta_el_mensaje_del_kernel(s, self.tenant_id, self.conversation_id, peticion):
                await _registrar(s, foco.fila, "confirmation_requested", _datos_de_peticion(peticion, pendiente), "kernel")
                log.info("motor_confirmacion_de_dato_repedida", procedure_id=foco.proc.id)
                return False
            await _confirmar_pendiente(s, foco)
            log.info("motor_dato_confirmado_al_empezar", procedure_id=foco.proc.id)
            return True

    async def _no_al_resumen(self, s: AsyncSession, foco: _Foco, pendiente: Mapping[str, Any]) -> bool:
        """El cliente rechazó la acción que esperaba su «sí»: se reemplaza por una petición anulada, como en
        `_anular_peticion`. Cambia el `seq`, así que el botón del resumen ya no vale, y la acción vuelve a
        pedir la confirmación si se llama otra vez. No cierra la tarea: «No» también puede ser «cambia
        algo», y eso lo decide el modelo. Bajo el lock."""
        if pendiente.get("kind") != "action":
            return False
        peticion = _evento_por_seq(await _eventos(s, foco), pendiente.get("seq"))
        if peticion is None or peticion.data.get("args_hash") == "anulada":
            return False
        directo = _fresca(peticion, await _ultimo_inbound_respondido(s, self.tenant_id, self.conversation_id))
        if not rechaza_lo_pedido(self.texto_cliente, directo=directo):
            return False
        fila = await _registrar(
            s, foco.fila, "confirmation_requested",
            {"target": {"kind": "action", "name": str(pendiente.get("name") or "")}, "args_hash": "anulada"}, "kernel",
        )
        # No es una petición de este turno: sale la respuesta del modelo, no el mensaje del kernel.
        self._seq_al_empezar[foco.fila.id] = int(fila.last_seq)
        log.info("motor_peticion_rechazada", procedure_id=foco.proc.id, accion=pendiente.get("name"), directo=directo)
        return True

    async def _si_al_resumen(self, s: AsyncSession, foco: _Foco, pendiente: Mapping[str, Any]) -> bool:
        """Un «sí» a secas que contesta directo el resumen confirma la acción o la etapa. Bajo el lock."""
        if not es_si_directo(self.texto_cliente):
            return False
        peticion = _evento_por_seq(await _eventos(s, foco), pendiente.get("seq"))
        if not _fresca(peticion, await _ultimo_inbound_respondido(s, self.tenant_id, self.conversation_id)):
            return False
        eco = await _mensaje_contestado_por_el_turno(
            s, self.tenant_id, self.conversation_id, peticion, self.texto_cliente
        )
        if not _contesta_el_resumen(eco, peticion, pendiente):
            return False
        await _confirmar_pendiente(s, foco)
        log.info("motor_resumen_confirmado_al_empezar", procedure_id=foco.proc.id, kind=pendiente.get("kind"))
        return True

    async def _avanzar(self, task_id: uuid.UUID) -> None:
        for _ in range(_MAX_AVANCES):
            async with _con_lock(self.tenant_id, self.conversation_id) as s:
                foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
                if foco is None or foco.fila.id != task_id:
                    return
                stage, proc, tarea = foco.stage, foco.proc, foco.tarea
                eventos_etapa = motor.eventos_de_la_etapa(await _eventos(s, foco))
                fila_id = foco.fila.id
                if motor.es_terminal(stage):
                    if not (proc.completion and proc.completion.events):
                        await _completar(s, foco.fila, proc, "etapa_final")
                        self._cambio = True
                    return
                if not motor.salida_cumplida(proc, stage, tarea, eventos_etapa):
                    return
                valores_hash = motor.hash_args(motor.valores(tarea))
                if motor.puerta_de_salida(stage) and not motor.etapa_confirmada(eventos_etapa, stage, valores_hash):
                    pendiente = tarea.pending_confirmation or {}
                    peticion = _evento_por_seq(eventos_etapa, pendiente.get("seq"))
                    misma = (
                        pendiente.get("kind") == "stage" and pendiente.get("name") == stage.id
                        and peticion is not None and peticion.data.get("args_hash") == valores_hash
                    )
                    if not misma:  # un dato cambió después del sí: se vuelve a pedir
                        await _registrar(
                            s, foco.fila, "confirmation_requested",
                            {"target": {"kind": "stage", "name": stage.id}, "args_hash": valores_hash}, "kernel",
                        )
                    return
                seq, precondiciones, datos = tarea.last_seq, list(stage.preconditions), motor.valores(tarea)
            # Precondiciones sin lock: corren como cualquier acción del turno.
            for pre in precondiciones:
                motivo = await self._precondicion(pre, datos, f"pre-{fila_id}-{seq}-{pre}")
                if motivo is not None:
                    async with _con_lock(self.tenant_id, self.conversation_id) as s:
                        foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
                        if foco is not None and foco.fila.id == task_id and foco.tarea.last_seq == seq:
                            await _registrar(s, foco.fila, "precondition_failed", {"action": pre, "reason": motivo}, "kernel")
                    return
            async with _con_lock(self.tenant_id, self.conversation_id) as s:
                foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
                if foco is None or foco.fila.id != task_id or foco.tarea.last_seq != seq:
                    return  # otra escritura movió la tarea mientras corrían las precondiciones
                destino = motor.siguiente(foco.proc, foco.stage)
                if destino is None:
                    # Salió la última etapa: el recorrido terminó, declare o no eventos de cierre
                    # (HU-AOS-07). Solo una última etapa SIN `exitWhen` espera su evento (arriba).
                    await _completar(s, foco.fila, foco.proc, "etapa_final")
                    self._cambio = True
                    return
                await _registrar(
                    s, foco.fila, "stage_entered", {"from_stage": foco.stage.id, "to_stage": destino.id}, "kernel"
                )
                self._cambio = True

    async def _precondicion(self, accion: str, datos: Mapping[str, Any], clave: str) -> str | None:
        """None si se cumple; si no, el código del motivo. Args = datos de la tarea con el nombre
        de una propiedad del input schema de la acción. "Se cumple" = resultado sin `error`, sin
        `ok: false` y que no pide confirmación (una precondición es una lectura)."""
        if self.ejecutor is None:
            return "precondicion_sin_ejecutor"
        from core.mcp.host import mcp_host

        herramienta = mcp_host.get_tool(accion)
        esquema = (herramienta.parameters if herramienta is not None else {}) or {}
        propiedades = esquema.get("properties") or {}
        args = {k: datos[k] for k in propiedades if datos.get(k) is not None}
        if any(r not in args for r in esquema.get("required") or []):
            return "precondicion_sin_datos"
        try:
            resultado = await self.ejecutor(accion, args, clave)
        except Exception as exc:
            log.warning("motor_precondicion_fallo", accion=accion, error=type(exc).__name__)
            return "precondicion_fallida"
        if not isinstance(resultado, dict) or resultado.get("error") or resultado.get("ok") is False:
            return "precondicion_fallida"
        if resultado.get("status") == "confirmation_required":
            return "precondicion_fallida"
        return None

    # -- comandos (los ofrece HU-AOS-06; aquí se aplican)
    async def aplicar_comando(self, nombre: str, args: Mapping[str, Any]) -> ResultadoComando:
        try:
            if nombre == "iniciar_procedimiento":
                datos = args.get("datos")
                return await self._iniciar(
                    str(args.get("procedure_id") or ""), datos if isinstance(datos, Mapping) else {}
                )
            if nombre == "actualizar_tarea":
                slots = args.get("slots")
                return await self._actualizar(slots if isinstance(slots, Mapping) else {})
            if nombre == "confirmar_tarea":
                return await self._confirmar()
            if nombre == "cancelar_tarea":
                return await self._cancelar()
            if nombre == comandos.PASAR:
                return await self._pasar(str(args.get("agente") or ""))
            if nombre == comandos.ENCARGAR:
                entradas = args.get("entradas")
                return await self._encargar(
                    str(args.get("agente") or ""),
                    str(args.get("procedimiento") or ""),
                    entradas if isinstance(entradas, Mapping) else {},
                )
            if nombre == comandos.CONSULTAR:
                parametros = args.get("parametros")
                return await self._consultar(
                    str(args.get("agente") or ""),
                    str(args.get("consulta") or ""),
                    parametros if isinstance(parametros, Mapping) else {},
                )
        except _NoGobierna:
            return ResultadoComando(False, [mensaje("sin_tarea")])
        except Exception as exc:
            log.warning("motor_comando_fallo", comando=nombre, error=type(exc).__name__)
            return ResultadoComando(False, [mensaje("error_interno")])
        raise ValueError(f"comando desconocido: {nombre}")

    def _acciones(self) -> list[str]:
        """Acciones de la etapa en foco que de verdad se ofrecen (las filtradas por conexión o por
        la salud del pack no)."""
        if self._foco is None:
            return []
        ofrecidas = {t.name for t in self._candidatas}
        return [a for a in self._foco.stage.actions if a in ofrecidas]

    async def _terminar_comando(self, task_id: uuid.UUID | None) -> ResultadoComando:
        # `_cambio` queda encendido: el `tras_lote` del loop recalcula las tools de la vuelta
        # siguiente (las de la etapa nueva y los comandos que ahora aplican).
        self._cambio = True
        if task_id is not None:
            await self._avanzar_seguro(task_id)
        await self._releer_seguro()
        return ResultadoComando(True, [], self._acciones(), self.tarjeta)

    async def _iniciar(self, procedure_id: str, datos: Mapping[str, Any] | None = None) -> ResultadoComando:
        """Abre la tarea y, con `datos`, guarda lo que el cliente ya había dicho. La tarea queda abierta aunque un dato
        no sirva: el error vuelve con `ok` y el modelo lo corrige con `actualizar_tarea`."""
        from core.kernel import decisions

        if decisions.handoff_pendiente():
            return ResultadoComando(False, [mensaje("tarea_en_curso")])
        proc = self.procedimientos.get(procedure_id)
        if proc is None or not await self._sigue_sano(proc):
            return ResultadoComando(False, [mensaje("procedimiento_no_disponible")])
        async with _con_lock(self.tenant_id, self.conversation_id) as s:
            abiertas = await state.tareas_abiertas(s, tenant_id=self.tenant_id, conversation_id=self.conversation_id)
            if any(f.status == "active" and f.stack_position == 0 for f in abiertas) or any(
                f.procedure_id == proc.id for f in abiertas
            ):
                return ResultadoComando(False, [mensaje("tarea_en_curso")])
            fila = await state.iniciar(
                s, tenant_id=self.tenant_id, conversation_id=self.conversation_id, procedure_id=proc.id,
                procedure_version=proc.version, stage=proc.stages[0].id, actor="kernel",
                turn_id=turno_vigente.turno_id(), owner_instance_id=_agente_del_turno_id(),
            )
            task_id = fila.id
        self._seq_al_empezar[task_id] = 1
        resultado = await self._terminar_comando(task_id)
        # Se recalcula para el procedimiento elegido: el schema junta los de todos los candidatos.
        admitidos = datos_al_iniciar(proc, self._permitidos) if datos else {}
        # De a uno, por el camino de siempre (`_actualizar` es todo o nada): uno inválido no pierde los demás.
        errores = [
            mensaje("dato_despues_de_iniciar", dato=n) if n in proc.slots
            else mensaje("dato_desconocido", dato=_nombre_seguro(n))
            for n in list(datos or {})[:40] if n not in admitidos
        ]
        for nombre in (n for n in admitidos if (datos or {}).get(n) is not None):
            try:
                r = await self._actualizar({nombre: (datos or {})[nombre]}, solo_en=task_id)
            except Exception as exc:
                log.warning("motor_dato_al_iniciar_fallo", dato=nombre, error=type(exc).__name__)
                errores.append(mensaje("resolver_no_disponible", dato=nombre))
                continue
            errores.extend(r.errores)
            if r.ok:
                resultado = r
        return ResultadoComando(True, errores, resultado.acciones, resultado.tarjeta)

    async def _pasar(self, clave: str) -> ResultadoComando:
        """Fase 1 del handoff (HU-AOS-19): la guarda decide y, si acepta, el turno guarda el
        pendiente; el cambio de dueño lo aplica `handoff.cerrar` al cerrar el turno."""
        from core.db.session import get_session
        from core.kernel import a2a, decisions, handoff, router

        no_disponible = ResultadoComando(False, [comandos.texto("comando_no_disponible", comando=comandos.PASAR)])
        ctx = self._a2a
        if ctx is None or decisions.handoff_pendiente():
            return no_disponible
        destino = next((c for c in ctx.agentes if c.key == clave and c.role == "specialist"), None)
        if destino is None or destino.instance_id == ctx.agente.instance_id:
            return no_disponible
        async with get_session() as s:
            filas = await state.tareas_abiertas(s, tenant_id=self.tenant_id, conversation_id=self.conversation_id)
            ctx.estado.cambios_de_dueno = await router.cambios_de_dueno(s, self.tenant_id, self.conversation_id)
        if ctx.estado.turn_id is None:
            # El motor se arma antes de escribir la cabecera del turno (`enrutar`): el `turn_id` se
            # toma cuando ya existe.
            ctx.estado.turn_id = turno_vigente.turno_id()
        desde = ctx.agente.instance_id
        # Contrato expuesto: un destino que no declara una tarea abierta no la podría gobernar.
        propias = handoff.propias(filas, desde)
        grafo = ctx.grafo if handoff.declara(destino, {f.procedure_id for f in propias}) else ctx.grafo.sin(desde, destino.instance_id)
        decision = await a2a.registrar(
            ctx.estado, a2a.Operacion(desde, destino.instance_id, "handoff", "handoff"), grafo, ctx.limites
        )
        negado = ResultadoComando(False, [comandos.texto("pasar_negado", agente=escapar(clave))])
        if not decision.permitido:
            return negado
        try:
            a2a.liberar(ctx.estado, decision.call_id)
            pendiente = handoff.Pendiente(
                ctx.estado, decision.call_id, desde, destino.instance_id, self.conversation_id,
                frozenset(f.id for f in filas),
            )
            anotado = decisions.anotar_handoff(pendiente)
        except Exception as exc:
            log.warning("motor_handoff_fallo", error=type(exc).__name__)
            anotado = False
        if not anotado:
            # Sin turno abierto no hay fase 2: se cancela ya y no se promete nada.
            async with get_session() as s:
                await a2a.cerrar_handoff(
                    s, ctx.estado, call_id=decision.call_id, desde=desde, hacia=destino.instance_id, aplicado=False,
                    razon="error",
                )
            return negado
        self._cambio = True
        await self._releer_seguro()
        return ResultadoComando(
            True, [], self._acciones(), self.tarjeta, aviso=comandos.texto("pasar_aceptado", agente=escapar(clave))
        )

    def _turno_a2a(self) -> None:
        if self._a2a is not None and self._a2a.estado.turn_id is None:
            self._a2a.estado.turn_id = turno_vigente.turno_id()

    async def _encargar(self, clave: str, procedure_id: str, entradas: Mapping[str, Any]) -> ResultadoComando:
        """Encargo (HU-AOS-19 parte 2, adenda de ADR-0116 §4): una sub-tarea del destino que se
        completa sin LLM en una sola transacción; si le falta un dato, no queda nada."""
        from core.kernel import a2a, colaboracion

        no_disponible = ResultadoComando(False, [comandos.texto("comando_no_disponible", comando=comandos.ENCARGAR)])
        ctx = self._a2a
        oferta = {(k, p.id): p for k, p in self._oferta_encargos()}
        proc = oferta.get((clave, procedure_id))
        if ctx is None or self._foco is None or proc is None:
            return no_disponible
        destino = ctx.destinos("delegate")[clave]
        nombres = [str(n) for n in list(entradas)[:40]]
        self._turno_a2a()
        decision = await a2a.registrar(
            ctx.estado,
            a2a.Operacion(
                ctx.agente.instance_id, destino.instance_id, "delegate", procedure_id,
                dict(entradas), colaboracion.clases_de(proc, nombres),
            ),
            ctx.grafo,
            ctx.limites,
        )
        if not decision.permitido:
            return ResultadoComando(False, [comandos.texto("colaboracion_negada", agente=escapar(clave))])
        ok = False
        try:
            if not registro.gobernable(proc, self._permitidos) or not await self._sigue_sano(proc):
                return ResultadoComando(False, [mensaje("procedimiento_no_disponible")])
            r = await self._sub_tarea(proc, destino, entradas, decision.call_id)
            ok = r.ok
            if ok and decision.enlace is not None and "pii" not in decision.enlace.data_classes and r.resultado:
                r.resultado = {
                    n: v for n, v in r.resultado.items() if n not in proc.slots or proc.slots[n].dataClass != "pii"
                }
            if ok:
                r.aviso = comandos.texto("encargo_listo", agente=escapar(clave))
            return r
        finally:
            await _liquidar_seguro(ctx.estado, decision.call_id, ok=ok)

    async def _sub_tarea(
        self, proc: Procedure, destino: Any, entradas: Mapping[str, Any], call_id: uuid.UUID
    ) -> ResultadoComando:
        escribibles = comandos.escribibles(proc)
        errores: list[str] = []
        validos: dict[str, Any] = {}
        ctx_herr = _contexto_de_herramienta(
            self.conversation_id, self.customer_id, self.channel, f"encargo-{call_id}", identidad=destino
        )
        try:
            async with asyncio.timeout(_PRESUPUESTO_RESOLVERS_S):
                for nombre, valor in list(entradas.items())[:40]:
                    slot = proc.slots.get(str(nombre))
                    if slot is None or str(nombre) not in escribibles:
                        errores.append(mensaje("dato_desconocido", dato=_nombre_seguro(nombre)))
                        continue
                    v, error = await _validar_dato(proc, str(nombre), slot, valor, ctx_herr, dict(validos), self._permitidos)
                    if error is not None:
                        errores.append(error)
                    else:
                        validos[str(nombre)] = v
        except TimeoutError:
            return ResultadoComando(False, [mensaje("resolver_no_disponible", dato="los datos")])
        if errores:
            return ResultadoComando(False, errores)
        dudosos = await self._correos_dudosos(proc, validos)
        if dudosos:
            return ResultadoComando(False, dudosos)
        assert self._foco is not None
        padre = self._foco.fila.id
        try:
            async with _con_lock(self.tenant_id, self.conversation_id) as s:
                # El padre se relee bajo el lock: otro turno pudo cerrarlo.
                actual = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
                if actual is None or actual.fila.id != padre:
                    return ResultadoComando(False, [mensaje("sin_tarea")])
                no_dichos = await self._no_dichos(s, proc, entradas, validos)
                if no_dichos:
                    return ResultadoComando(False, [mensaje("dato_no_dicho", dato=n) for n in no_dichos])
                fila = await state.iniciar(
                    s, tenant_id=self.tenant_id, conversation_id=self.conversation_id, procedure_id=proc.id,
                    procedure_version=proc.version, stage=proc.stages[0].id, actor="kernel",
                    turn_id=turno_vigente.turno_id(), owner_instance_id=destino.instance_id, parent_task_id=padre,
                )
                for nombre, v in validos.items():
                    fila = await _registrar(
                        s, fila, "slot_set",
                        {"slot": nombre, "value": v, "source": "llm", "data_class": proc.slots[nombre].dataClass}, "llm",
                    )
                for _ in range(_MAX_AVANCES):
                    tarea = state.proyeccion_de(fila)
                    stage = motor.etapa(proc, tarea.stage)
                    if stage is None:
                        raise _EncargoIncompleto([])
                    if motor.es_terminal(stage):
                        fila = await _registrar(s, fila, "completed", {"reason": "encargo"}, "kernel")
                        break
                    if not motor.salida_cumplida(proc, stage, tarea, []):
                        assert stage.exitWhen is not None
                        vals = motor.valores(tarea)
                        raise _EncargoIncompleto([n for n in stage.exitWhen.slots if vals.get(n) is None])
                    destino_etapa = motor.siguiente(proc, stage)
                    if destino_etapa is None:
                        fila = await _registrar(s, fila, "completed", {"reason": "encargo"}, "kernel")
                        break
                    fila = await _registrar(
                        s, fila, "stage_entered", {"from_stage": stage.id, "to_stage": destino_etapa.id}, "kernel"
                    )
                else:
                    raise _EncargoIncompleto([])
                final = motor.valores(state.proyeccion_de(fila))
        except _EncargoIncompleto as exc:
            faltan = ", ".join(exc.faltan[:10]) or "-"
            return ResultadoComando(False, [comandos.texto("encargo_incompleto", faltan=faltan)])
        await self._avisar_datos(proc.id, {n: v for n, v in validos.items() if proc.slots[n].dataClass != "payment"})
        return ResultadoComando(True, [], self._acciones(), self.tarjeta, resultado={n: v for n, v in final.items() if v is not None})

    async def _consultar(self, clave: str, consulta_id: str, parametros: Mapping[str, Any]) -> ResultadoComando:
        """Consulta (HU-AOS-19 parte 2, adenda de ADR-0116 §5): la acción del destino con su
        identidad y la salida validada contra `outputSchema`; entra como dato."""
        from core.kernel import a2a
        from core.kernel.esquema_salida import errores as errores_de_salida
        from core.mcp.host import mcp_host

        no_disponible = ResultadoComando(False, [comandos.texto("comando_no_disponible", comando=comandos.CONSULTAR)])
        ctx = self._a2a
        consulta = dict(((k, c.id), c) for k, c in self._oferta_consultas()).get((clave, consulta_id))
        if ctx is None or consulta is None or self.ejecutor_de_consulta is None:
            return no_disponible
        destino = ctx.destinos("query")[clave]
        self._turno_a2a()
        decision = await a2a.registrar(
            ctx.estado,
            a2a.Operacion(ctx.agente.instance_id, destino.instance_id, "query", consulta_id, dict(parametros), ("internal",)),
            ctx.grafo,
            ctx.limites,
        )
        if not decision.permitido:
            return ResultadoComando(False, [comandos.texto("colaboracion_negada", agente=escapar(clave))])
        ok = False
        resultado: Any = None
        try:
            herramienta = mcp_host.get_tool(consulta.accion)
            esquema = (herramienta.parameters if herramienta is not None else {}) or {}
            propiedades = esquema.get("properties") or {}
            args = {k: v for k, v in parametros.items() if k in propiedades}
            tope_s = (decision.enlace.timeout_ms if decision.enlace is not None else 15_000) / 1000
            if herramienta is not None and not any(r not in args for r in esquema.get("required") or []):
                try:
                    async with asyncio.timeout(tope_s):
                        resultado = await self.ejecutor_de_consulta(
                            destino, consulta.accion, args, f"query-{decision.call_id}"
                        )
                except Exception as exc:
                    log.warning("motor_consulta_fallo", error=type(exc).__name__)
                    resultado = None
            ok = (
                isinstance(resultado, dict)
                and not resultado.get("error")
                and resultado.get("ok") is not False
                and resultado.get("status") != "confirmation_required"
                and not errores_de_salida(resultado, consulta.output_schema)
            )
            if ok:
                resultado = _proyectar(resultado, consulta.output_schema)
                con_pii = decision.enlace is not None and "pii" in decision.enlace.data_classes
                # Un schema abierto (sin propiedades declaradas) puede traer PII: solo con `pii`.
                ok = resultado is not None and (con_pii or bool(consulta.output_schema.get("properties")))
        finally:
            await _liquidar_seguro(ctx.estado, decision.call_id, ok=ok, resultado=resultado if ok else None)
        if not ok:
            return ResultadoComando(False, [comandos.texto("consulta_fallida", agente=escapar(clave))])
        return ResultadoComando(
            True, [], self._acciones(), self.tarjeta,
            aviso=comandos.texto("consulta_lista", agente=escapar(clave)), resultado=resultado,
        )

    async def _exigir_foco_sano(self) -> None:
        """Los comandos que escriben no gobiernan la tarea de un pack que se auto-desactivó a mitad
        del turno (sus resolvers no se llaman)."""
        if self._foco is not None and not await self._sigue_sano(self._foco.proc):
            raise _NoGobierna

    async def _sigue_sano(self, proc: Procedure) -> bool:
        """La habilidad del procedimiento sigue sana para el negocio (un pack que se
        auto-desactivó a mitad del turno no abre tareas nuevas). Fail-closed."""
        try:
            from core.plugin_manager import plugin_manager

            rotos = set(await plugin_manager.disabled_plugins_for_tenant(self.tenant_id))
        except Exception as exc:
            log.warning("motor_salud_de_packs_fallo", error=type(exc).__name__)
            return False
        return registro.gobernable(proc, self._permitidos - rotos)

    async def _actualizar(self, slots: Mapping[str, Any], solo_en: uuid.UUID | None = None) -> ResultadoComando:
        """`solo_en`: la tarea que tiene que seguir en foco (la recién abierta); si es otra, no se escribe."""
        await self._exigir_foco_sano()
        async with _con_lock(self.tenant_id, self.conversation_id) as s:
            foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
            if foco is None or (solo_en is not None and foco.fila.id != solo_en):
                raise _NoGobierna
            proc = foco.proc
            # El servidor usa la misma lista que el schema del comando: un dato con `setBy`, de
            # ubicación o archivo, o con candidatos no lo escribe el modelo.
            escribibles = comandos.escribibles(proc)
            errores: list[str] = []
            validos: dict[str, Any] = {}
            ctx = _contexto_de_herramienta(
                self.conversation_id, self.customer_id, self.channel, f"{self.conversation_id}:resolver"
            )
            datos = motor.valores(foco.tarea)
            try:
                # Un presupuesto para todos los resolvers: corren con la conversación bloqueada.
                async with asyncio.timeout(_PRESUPUESTO_RESOLVERS_S):
                    for nombre, valor in list(slots.items())[:40]:
                        slot = proc.slots.get(str(nombre))
                        if slot is None:
                            errores.append(mensaje("dato_desconocido", dato=_nombre_seguro(nombre)))
                            continue
                        if slot.setBy is not None or str(nombre) not in escribibles:
                            errores.append(mensaje("dato_del_servidor", dato=nombre))
                            continue
                        v, error = await _validar_dato(
                            proc, nombre, slot, valor, ctx, {**datos, **validos}, self._permitidos
                        )
                        if error is not None:
                            errores.append(error)
                        else:
                            validos[nombre] = v
            except TimeoutError:
                return ResultadoComando(False, [mensaje("resolver_no_disponible", dato="los datos")], list(foco.stage.actions))
            if errores:  # todo o nada: el modelo corrige, nunca se adivina
                return ResultadoComando(False, errores, list(foco.stage.actions))
            dudosos = await self._correos_dudosos(proc, validos)
            if dudosos:  # todo o nada, como los demás errores
                return ResultadoComando(False, dudosos, list(foco.stage.actions))
            no_dichos = await self._no_dichos(s, proc, slots, validos)
            if no_dichos:  # todo o nada, como los demás errores
                errores = [mensaje("dato_no_dicho", dato=n) for n in no_dichos]
                return ResultadoComando(False, errores, list(foco.stage.actions))
            cambian = {n: p for n, v in validos.items() if (p := _previo(foco.tarea, n, v)) is not None}
            if cambian and motor.datos_congelados(foco.proc, await _eventos(s, foco)):
                errores = [mensaje("dato_bloqueado", dato=n) for n in cambian]
                return ResultadoComando(False, errores, list(foco.stage.actions))
            por_confirmar: str | None = None
            ya_vistos = {n for n, v in validos.items() if motor.repite_lo_confirmado(proc, foco.tarea, n, v)}
            for nombre, v in validos.items():
                if nombre in ya_vistos:
                    continue
                fila = await _registrar(
                    s, foco.fila, "slot_set",
                    {"slot": nombre, "value": v, "source": "llm", "data_class": proc.slots[nombre].dataClass}, "llm",
                )
                # La confirmación de un dato que exige la salida de una etapa la pide el punto de
                # reposo cuando es lo único que falta (`_pedir_dato_debido`, adenda 2026-10-12);
                # aquí solo la de un dato `confirm` que ninguna etapa exige (como antes).
                if proc.slots[nombre].confirm and por_confirmar is None and nombre not in _confirmados_por_salida(proc):
                    por_confirmar = nombre
                foco = _Foco(fila=fila, tarea=state.proyeccion_de(fila), proc=proc, stage=foco.stage)
            if cambian:
                foco = await self._tras_cambio(s, foco, cambian, set(validos))
            if por_confirmar is not None and foco.tarea.pending_confirmation is None:
                await _registrar(
                    s, foco.fila, "confirmation_requested", {"target": {"kind": "slot", "name": por_confirmar}}, "kernel"
                )
            task_id = foco.fila.id
            procedure_id = proc.id
            aceptados = {str(n): v for n, v in validos.items() if proc.slots[n].dataClass != "payment"}
        # Solo con la transacción ya confirmada: un fallo dentro del bloque no deja el dato contado.
        self.datos_fijados.update(str(n) for n in validos)
        await self._avisar_datos(procedure_id, aceptados)
        return await self._terminar_comando(task_id)

    async def _avisar_datos(self, procedure_id: str, datos: Mapping[str, Any]) -> None:
        """`procedure.slots_set` fuera del lock y best-effort (un handler que falla no toca el
        comando): así el lead del pack se completa aunque con foco sus tools no se ofrezcan."""
        if not datos:
            return
        from core.shared.events import ON_PROCEDURE_SLOTS_SET, event_bus

        try:
            await event_bus.emit(
                ON_PROCEDURE_SLOTS_SET,
                tenant_id=self.tenant_id,
                conversation_id=self.conversation_id,
                customer_id=self.customer_id,
                procedure_id=procedure_id,
                datos=dict(datos),
            )
        except Exception as exc:
            log.warning("motor_aviso_de_datos_fallo", error=type(exc).__name__)

    async def _correos_dudosos(self, proc: Procedure, validos: Mapping[str, Any]) -> list[str]:
        """Correos con un dominio mal escrito de la tabla (`gmai.com`, smoke de test 2026-10-20: el
        acceso del negocio nuevo se fue a ese correo). La primera vez se rechaza con la sugerencia
        y el modelo le pregunta al cliente; un segundo intento con el MISMO valor (el cliente dijo
        que está bien así) se acepta. Solo en `actualizar_tarea`: un dato del servidor o de un
        botón no pasa por aquí. Si Redis falla, se acepta (es una sugerencia, no una guarda)."""
        errores: list[str] = []
        for nombre, valor in validos.items():
            if proc.slots[nombre].format != "email":
                continue
            sugerido = motor.dominio_sugerido(valor)
            if sugerido is None or await _segundo_intento_de_correo(
                self.tenant_id, self.conversation_id, str(valor), self.texto_cliente
            ):
                continue
            log.info("motor_correo_dudoso", procedure_id=proc.id, dato=nombre)
            errores.append(mensaje("correo_dudoso", dato=nombre, sugerido=sugerido))
        return errores

    async def _no_dichos(
        self, s: AsyncSession, proc: Procedure, crudos: Mapping[str, Any], validos: Mapping[str, Any]
    ) -> list[str]:
        """Datos personales (`pii`/`payment`) que el modelo quiere fijar y el cliente NO escribió en
        la conversación (adenda 2026-10-12 de ADR-0113): se rechazan. El caso real: el nombre del
        perfil de WhatsApp fijado como `full_name` sin que el cliente lo diera. El teléfono que
        verifica el canal sí vale. Una consulta por comando, solo si hay un dato personal."""
        personales = [n for n in validos if proc.slots[n].dataClass in ("pii", "payment")]
        if not personales:
            return []
        textos, telefonos = await _lo_dicho_por_el_cliente(s, self.tenant_id, self.conversation_id, self.customer_id)
        if self.texto_cliente:
            textos.append(self.texto_cliente)
        # El teléfono del canal solo respalda un dato que ES un teléfono (no un documento).
        return [
            n for n in personales
            if not motor.dicho_por_el_cliente(
                [crudos.get(n), validos[n]], textos, telefonos if proc.slots[n].format == "phone" else ()
            )
        ]

    async def _confirmar(self) -> ResultadoComando:
        """Exige la evidencia del turno, que pone el kernel (nunca un argumento del LLM): un "sí"
        explícito de confianza alta del cliente, posterior a la petición de confirmación."""
        await self._exigir_foco_sano()
        async with _con_lock(self.tenant_id, self.conversation_id) as s:
            foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
            if foco is None:
                raise _NoGobierna
            pendiente = foco.tarea.pending_confirmation
            if not pendiente:
                return ResultadoComando(False, [mensaje("sin_confirmacion_pendiente")], list(foco.stage.actions))
            pedida_en_este_turno = int(pendiente.get("seq") or 0) > self._seq_al_empezar.get(foco.fila.id, 0)
            peticion = _evento_por_seq(await _eventos(s, foco), pendiente.get("seq"))
            respondido = await _ultimo_inbound_respondido(s, self.tenant_id, self.conversation_id)
            # El sí escrito contesta la petición del turno inmediatamente anterior, no una vieja.
            del_turno_anterior = _fresca(peticion, respondido)
            kind = pendiente.get("kind")
            slot = foco.proc.slots.get(str(pendiente.get("name") or "")) if kind == "slot" else None
            # Un dato acepta un asentimiento; una acción o una etapa, solo el sí explícito
            # (adenda 2026-10-12 de ADR-0113, el mismo criterio que al empezar el turno).
            # Un dato que ya no está en el procedimiento cuenta como de pago: criterio estricto.
            clase = slot.dataClass if slot is not None else "payment"
            # El eco solo ayuda a la confirmación de una acción o una etapa (no a un dato pii), y no
            # hace falta si la petición es de este turno (sale `falta_confirmacion` de todos modos).
            eco = (
                ""
                if pedida_en_este_turno or (kind == "slot" and clase == "pii")
                else await _texto_del_mensaje_del_kernel(s, self.tenant_id, self.conversation_id, peticion)
            )
            # El «sí» a secas al resumen ya se resolvió al empezar el turno (`_si_al_resumen`): aquí
            # solo llega lo que no cumplió, y sigue el criterio estricto.
            suficiente = confirmacion_suficiente(self.texto_cliente, kind=kind, data_class=clase, eco=eco)
            if kind == "slot" and slot is not None and slot.dataClass == "pii":
                # El sí a secas de un dato contesta solo el mensaje que llevó la petición.
                del_turno_anterior = del_turno_anterior and await _contesta_el_mensaje_del_kernel(
                    s, self.tenant_id, self.conversation_id, peticion
                )
            if pedida_en_este_turno:
                return ResultadoComando(False, [mensaje("falta_confirmacion")], list(foco.stage.actions))
            if not suficiente:
                if self.por_boton:
                    # El toque de un botón que no se aceptó no vence la petición que el aviso le
                    # pide contestar. Un "sí" a secas, en cambio, sigue venciéndola (adenda de ADR-0113).
                    await _renovar_peticion(s, foco, peticion, pendiente)
                return ResultadoComando(False, [mensaje("falta_confirmacion")], list(foco.stage.actions))
            if not del_turno_anterior:
                # El cliente quiere confirmar, pero la petición venció: se vuelve a pedir y sale el
                # mensaje del kernel (adenda 2026-10-12). La de una acción la vuelve a pedir la
                # acción misma (con sus argumentos, para un resumen fiel).
                if kind == "action":
                    return ResultadoComando(
                        False, [mensaje("confirmacion_vencida", accion=str(pendiente.get("name") or ""))],
                        list(foco.stage.actions),
                    )
                await _registrar(s, foco.fila, "confirmation_requested", _datos_de_peticion(peticion, pendiente), "kernel")
                return ResultadoComando(False, [mensaje("confirmacion_repedida")], list(foco.stage.actions))
            await _confirmar_pendiente(s, foco)
            task_id = foco.fila.id
        return await self._terminar_comando(task_id)

    async def _cancelar(self) -> ResultadoComando:
        async with _con_lock(self.tenant_id, self.conversation_id) as s:
            foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
            if foco is None:
                raise _NoGobierna
            await _registrar(s, foco.fila, "cancelled", {"reason": "pedido_del_cliente"}, "llm")
            await _devolver_control(s, foco.fila, foco.proc)
        return await self._terminar_comando(None)


    # -- política de modelo y confirmación (HU-AOS-09)
    @property
    def riesgo_alto(self) -> bool:
        """La etapa en foco declara `risk: high` (con la proyección del inicio del turno)."""
        return self.en_foco and self._foco is not None and self._foco.stage.risk == "high"

    async def confirmacion_del_turno(
        self, *, hubo_acciones: bool = False, respuesta: str = ""
    ) -> ConfirmacionDelTurno | None:
        """El mensaje de confirmación que reemplaza el texto del turno, o None.

        Solo si la tarea en foco quedó esperando una confirmación pedida EN ESTE turno. El cuerpo
        sale de los argumentos exactos que firma el botón (acción, solo las propiedades de su
        schema), de los datos de la tarea (etapa o dato) y de los montos que devolvió en el turno
        la acción que el procedimiento declara como fuente (`claims` de tipo `amount`); nunca del
        texto del modelo. Fail-closed: si la petición es de este turno pero no hay un resumen fiel
        (faltan los args, un monto es ambiguo o choca con un argumento, o algo falla), sale el
        texto fijo `sin_resumen`, sin datos ni botón. Solo si no se pudo leer la tarea, None.

        `hubo_acciones`: en el turno corrió alguna acción; su respuesta no se tapa repitiendo la
        pregunta por un dato (`_repedir_dato_sin_contestar`).
        `respuesta`: el texto del modelo, ya verificado. Si el cliente preguntó algo, sale antes de la
        pregunta por el dato (`ConfirmacionDelTurno.antes`)."""
        pedida: tuple[uuid.UUID, int, dict[str, Any]] | None = None
        antes = ""
        try:
            if (repedida := await self._repedir_dato_sin_contestar(hubo_acciones, respuesta)) is not None:
                pedida, antes = repedida
        except Exception as exc:  # best-effort: el turno sigue con el texto del modelo
            log.warning("motor_repedir_dato_fallo", error=type(exc).__name__)
        try:
            pedida = pedida or await self._pedir_accion_debida()
        except Exception as exc:  # best-effort: el turno sigue con el texto del modelo
            log.warning("motor_pedir_accion_fallo", error=type(exc).__name__)
        try:
            from core.db.session import get_session

            async with get_session() as s:
                foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
                if foco is None:
                    return None
                pendiente = foco.tarea.pending_confirmation or {}
                seq = int(pendiente.get("seq") or 0)
                if not seq or seq <= self._seq_al_empezar.get(foco.fila.id, 0):
                    return None
                peticion = _evento_por_seq(await _eventos(s, foco), seq)
                if peticion is not None and peticion.data.get("renovada"):
                    return None  # el cliente ya vio el resumen: se renovó su vigencia, no se pide otra vez
        except Exception as exc:
            log.warning("motor_confirmacion_del_turno_fallo", error=type(exc).__name__)
            if pedida is not None:
                # Sale el texto del modelo: la petición del kernel no puede quedar vigente sin que
                # el cliente haya visto el resumen del servidor.
                await self._anular_peticion(*pedida)
            return None
        from core.kernel.confirmacion import armar, sin_resumen

        try:
            args_hash = str((peticion.data.get("args_hash") if peticion is not None else "") or "")
            datos = await self._resumen_del_pack(foco, pendiente, args_hash, peticion)
            if datos is _SIN_RESUMEN_DEL_PACK:
                datos = self._datos_a_confirmar(foco, pendiente, args_hash)
            if datos is None:
                log.info("motor_confirmacion_sin_resumen", task_id=str(foco.fila.id))
                await self._anular_peticion(foco.fila.id, seq, pendiente)
                # Con una respuesta del modelo que entregar, sale esa: el cliente preguntó algo.
                return None if antes else ConfirmacionDelTurno(confirmacion=sin_resumen(), modo="explicit")
            boton = payload_de_confirmacion(self.tenant_id, foco.fila.id, seq, args_hash)
            zona = await self._zona_para_mostrar(datos)
            if pendiente.get("kind") == "slot":
                if pedida is None:  # el dato se dio en este turno: la respuesta a su pregunta tampoco se pierde
                    antes = self._respuesta_antes_del_dato(foco, str(pendiente.get("name") or ""), respuesta) or ""
                # Un dato sale siempre como texto, y basta un sí (adenda 2026-10-12 de ADR-0113).
                return ConfirmacionDelTurno(
                    confirmacion=armar(
                        foco.proc.title, datos, boton, es_dato=True, rotulos=rotulos_de(foco.proc), zona=zona
                    ),
                    modo="explicit",
                    antes=antes,
                )
            modo = "interactive_button" if foco.stage.confirmation == "interactive_button" else "explicit"
            # El resumen único (con los datos del cliente) no se recorta (adenda 2026-10-13).
            completo = pendiente.get("kind") == "action" and self._resumen_registrado(str(pendiente.get("name") or "")) is not None
            return ConfirmacionDelTurno(
                confirmacion=armar(
                    foco.proc.title, datos, boton, rotulos=rotulos_de(foco.proc), completo=completo, zona=zona
                ),
                modo=modo,
            )
        except Exception as exc:
            log.warning("motor_confirmacion_del_turno_fallo", error=type(exc).__name__)
            await self._anular_peticion(foco.fila.id, seq, pendiente)
            return None if antes else ConfirmacionDelTurno(confirmacion=sin_resumen(), modo="explicit")

    async def _zona_para_mostrar(self, datos: Sequence[Any]) -> ZoneInfo | None:
        """La zona del negocio si el resumen trae un `datetime`. Solo cambia cómo se lee la hora: si no se pudo
        leer, None (la hora sale en la zona del propio valor) y la confirmación sigue."""
        if not any(d.tipo == "datetime" for d in datos):
            return None
        from core.shared.tiempo_negocio import zona_del_negocio

        try:
            return await zona_del_negocio(self.tenant_id)
        except Exception as exc:
            log.warning("motor_zona_del_negocio_fallo", error=type(exc).__name__)
            return None

    async def _repedir_dato_sin_contestar(
        self, hubo_acciones: bool, respuesta: str
    ) -> tuple[tuple[uuid.UUID, int, dict[str, Any]], str] | None:
        """El kernel pidió confirmar un dato y el cliente contestó dando OTROS datos (adenda
        2026-12-28, d, de ADR-0113) o preguntando algo (adenda 2026-12-29, c).
        Sin esto el modelo lo repreguntaba con sus palabras y el «sí» a ese texto no valía
        (`_contesta_el_mensaje_del_kernel`): el cliente confirmaba dos veces.
        Se vuelve a registrar la misma petición y sale el mensaje del kernel, si:

        - es de un dato y de un turno anterior (la de este turno ya sale);
        - el cliente dio en este turno un dato nuevo o distinto, no preguntó ni negó nada y no corrió
          ninguna acción: sale solo la pregunta del kernel; o
        - preguntó algo sin negar: sale la respuesta del modelo y, al final, la pregunta del kernel en
          lugar de la repregunta del modelo, si se pueden juntar (`sin_la_repregunta`);
        - confirmar ese dato sigue siendo lo único que falta para salir de la etapa.

        Devuelve (tarea, seq, pendiente) de la petición, para anularla si después no se puede enviar, y
        el texto del modelo que va antes ("" si no va)."""
        from core.kernel.procedures.clasificador import pregunta_o_niega, pregunta_sin_negar

        previa = self._foco.tarea.pending_confirmation if self._foco is not None else None
        if previa is None or previa.get("kind") != "slot":
            return None
        pregunto = bool(respuesta) and pregunta_sin_negar(self.texto_cliente)
        if not pregunto and (hubo_acciones or pregunta_o_niega(self.texto_cliente)):
            return None
        async with _con_lock(self.tenant_id, self.conversation_id) as s:
            foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
            pendiente = foco.tarea.pending_confirmation if foco is not None else None
            if foco is None or _de_otro_agente(foco.fila) or not pendiente or pendiente.get("kind") != "slot":
                return None
            al_empezar = self._seq_al_empezar.get(foco.fila.id, 0)
            if int(pendiente.get("seq") or 0) > al_empezar:
                return None
            eventos = await _eventos(s, foco)
            if not pregunto and not _dio_un_dato_nuevo(eventos, al_empezar):
                return None
            debido = motor.dato_por_confirmar(foco.proc, foco.stage, replace(foco.tarea, pending_confirmation=None))
            if debido is None or debido != pendiente.get("name"):
                return None
            antes = self._respuesta_antes_del_dato(foco, debido, respuesta) if pregunto else ""
            if antes is None:
                return None
            peticion = _evento_por_seq(eventos, pendiente.get("seq"))
            fila = await _registrar(s, foco.fila, "confirmation_requested", _datos_de_peticion(peticion, pendiente), "kernel")
            pedida = (fila.id, int(fila.last_seq), {"kind": "slot", "name": debido})
        log.info("motor_dato_sin_contestar_repedido", procedure_id=foco.proc.id, etapa=foco.stage.id, con_respuesta=pregunto)
        return pedida, antes

    def _respuesta_antes_del_dato(self, foco: _Foco, nombre: str, respuesta: str) -> str | None:
        """Lo que contestó el modelo, para llevarlo antes de la pregunta del kernel por el dato `nombre`,
        o None si el cliente no preguntó o no se pueden juntar (adenda 2026-12-29, c, de ADR-0113)."""
        from core.kernel.confirmacion import rotulo_visible
        from core.kernel.procedures.clasificador import pregunta_sin_negar, sin_la_repregunta

        slot = foco.proc.slots.get(nombre)
        # Solo un dato personal: en los demás el mensaje del kernel sirve de eco para confirmar
        # (`_texto_del_mensaje_del_kernel`) y no puede llevar palabras del modelo.
        if not respuesta or slot is None or slot.dataClass != "pii" or not pregunta_sin_negar(self.texto_cliente):
            return None
        if self.channel == "instagram" and len(respuesta.encode()) > _MAX_ANTES_INSTAGRAM:
            return None
        valores = {n: str(v) for n, v in motor.valores(foco.tarea).items() if v}
        valor = valores.pop(nombre, "")
        rotulo = rotulo_visible(nombre, rotulos_de(foco.proc)) or ""
        return sin_la_repregunta(respuesta, rotulo, valor, cliente=self.texto_cliente, guardados=tuple(valores.values()))

    async def _pedir_accion_debida(self) -> tuple[uuid.UUID, int, dict[str, Any]] | None:
        """Punto de reposo de la ACCIÓN de salida (smoke de test 2026-10-20, hermano de
        `_pedir_dato_debido`): si la tarea en foco entró EN ESTE turno a una etapa con
        `confirmation` cuya salida es una acción que exige confirmación, y el modelo cerró el turno
        sin llamarla (escribió su propio resumen y «¿confirmas?»), el kernel pide la confirmación
        con el resumen único del servidor; `confirmacion_del_turno` lo envía en vez del texto del
        modelo. Así el cliente confirma una sola vez y lo que confirma lo armó el servidor.

        Solo si TODOS los argumentos de la acción salen de datos de la tarea con valor (así la
        llamada del modelo después del sí, ligada a los mismos datos, tiene el mismo hash y no
        sale otra tarjeta), si la acción tiene resumen de su habilidad y si no hay ninguna
        petición vigente. Nunca registra `action_requested` ni ejecuta nada. Devuelve (tarea, seq,
        pendiente) de la petición que registró, para anularla si después no se puede enviar."""
        from core.mcp.host import mcp_host

        async with _con_lock(self.tenant_id, self.conversation_id) as s:
            foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
            if foco is None or foco.tarea.pending_confirmation is not None:
                return None
            stage, proc = foco.stage, foco.proc
            herramienta_de = mcp_host.get_tool
            accion = motor.accion_de_salida_ligable(proc, stage, lambda a: _propiedades(herramienta_de(a)))
            if accion is None or self._fuera_del_agente(accion, stage.actions):
                return None
            al_empezar = self._seq_al_empezar.get(foco.fila.id, 0)
            eventos = await _eventos(s, foco)
            del_turno = [e for e in eventos if e.seq > al_empezar]
            entro = any(e.type == "stage_entered" and e.data.get("to_stage") == stage.id for e in del_turno)
            if not entro and mcp_host.get_requisitos(accion) is not None:
                # El cliente acaba de dar un dato que se pidió antes del resumen (adenda 2026-12-22).
                entro = any(e.type == "slot_set" for e in del_turno)
            if not entro or any(e.data.get("action") == accion for e in motor.eventos_de_la_etapa(eventos)):
                return None
            propiedades = _propiedades(mcp_host.get_tool(accion))
            valores = motor.valores(foco.tarea)
            if any(valores.get(p) is None for p in propiedades):
                return None
            args, distinto = await self._ligar(foco, accion, {p: valores[p] for p in propiedades})
            if distinto is not None:
                return None
            if await self._requisitos_que_faltan(foco, accion, args) is not None:
                # Faltan datos que el servidor va a exigir después del sí: el resumen no sale todavía.
                return None
            huella = await self._huella_del_pack(foco, accion, args)
            if not huella:  # sin resumen del pack (o no se pudo armar): el modelo sigue como siempre
                return None
            h = motor.hash_args(args)
            fila = await _registrar(
                s, foco.fila, "confirmation_requested",
                {"target": {"kind": "action", "name": accion}, "args_hash": h, "resumen": huella}, "kernel",
            )
            self._pedidas[h] = (accion, dict(args))
            pedida = (fila.id, int(fila.last_seq), {"kind": "action", "name": accion})
        log.info("motor_accion_por_confirmar", procedure_id=proc.id, etapa=stage.id, accion=accion)
        return pedida

    async def _anular_peticion(self, task_id: uuid.UUID, seq: int, pendiente: Mapping[str, Any]) -> None:
        """Sale `sin_resumen` para una petición de ACCIÓN de este turno (revisión de seguridad,
        adenda 2026-10-13): el cliente no vio lo que confirmaría (ni los documentos que aceptaría).
        Se reemplaza por una petición anulada (`args_hash` que ninguna llamada produce), así un «Sí,
        confirmo» a `sin_resumen` no confirma nada y la acción, al volver a llamarse, pide otra vez
        con su resumen. La de un dato igual (`_dato_anulado`). Bajo el lock; si la petición ya no es la vigente, no hace nada."""
        kind = pendiente.get("kind")
        if kind not in ("action", "slot"):
            return
        try:
            async with _con_lock(self.tenant_id, self.conversation_id) as s:
                foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
                actual = foco.tarea.pending_confirmation if foco is not None else None
                if foco is None or foco.fila.id != task_id or not actual or int(actual.get("seq") or 0) != seq:
                    return
                await _registrar(
                    s, foco.fila, "confirmation_requested",
                    {"target": {"kind": kind, "name": str(pendiente.get("name") or "")}, "args_hash": "anulada"},
                    "kernel",
                )
            log.info("motor_peticion_anulada_sin_resumen", task_id=str(task_id))
        except Exception as exc:
            log.warning("motor_anular_peticion_fallo", error=type(exc).__name__)

    async def salida_al_agotar(self, *, hubo_acciones: bool = False) -> tuple[str, ConfirmacionDelTurno | None] | None:
        """Se agotaron las vueltas del turno con el motor activo (adenda 2026-10-13 de ADR-0113):
        en vez de escalar, el kernel responde con lo que falta, si lo sabe.

        - el turno pidió una confirmación → su mensaje (como al cerrar un turno normal);
        - lo primero que falta son datos del cliente → la pregunta del kernel con todos los que
          faltan, en orden y como lista numerada;
        - lo único que falta es confirmar un dato → se pide y sale su mensaje.

        None (el loop escala como siempre) sin foco, si falta una acción o un dato del servidor, o
        si algo falla. Se audita sin valores."""
        try:
            confirmacion = await self.confirmacion_del_turno(hubo_acciones=hubo_acciones)
            if confirmacion is not None:
                return await self._auditar_sin_vueltas("confirmacion", confirmacion.confirmacion.texto, confirmacion)
            async with _con_lock(self.tenant_id, self.conversation_id) as s:
                foco = await _foco(s, self.tenant_id, self.conversation_id, self._permitidos)
                if foco is None:
                    return None
                datos = motor.siguientes_datos(foco.proc, foco.stage, foco.tarea)
                if not datos:
                    nombre = motor.dato_por_confirmar(foco.proc, foco.stage, foco.tarea)
                    if nombre is None:
                        return None
                    await _registrar(
                        s, foco.fila, "confirmation_requested", {"target": {"kind": "slot", "name": nombre}}, "kernel"
                    )
            if datos:
                from core.kernel.confirmacion import pregunta

                return await self._auditar_sin_vueltas("pregunta", pregunta(datos, rotulos_de(foco.proc)), None)
            confirmacion = await self.confirmacion_del_turno(hubo_acciones=hubo_acciones)
            if confirmacion is None:
                return None
            return await self._auditar_sin_vueltas("confirmacion_de_dato", confirmacion.confirmacion.texto, confirmacion)
        except Exception as exc:
            log.warning("motor_salida_al_agotar_fallo", error=type(exc).__name__)
            return None

    async def _auditar_sin_vueltas(
        self, salida: str, texto: str, confirmacion: ConfirmacionDelTurno | None
    ) -> tuple[str, ConfirmacionDelTurno | None]:
        from core.shared.audit import record_audit

        log.warning("motor_turno_sin_vueltas", salida=salida)
        await record_audit(
            actor="core:motor", action="sin_vueltas", conversation_id=self.conversation_id,
            input_data={"salida": salida},
        )
        return texto, confirmacion

    def _resumen_registrado(self, accion: str) -> Any:
        """La función de resumen de la acción, solo si su pack está permitido en el turno."""
        from core.mcp.host import mcp_host

        registrado = mcp_host.get_resumen(accion)
        return registrado[0] if registrado is not None and registrado[1] in self._permitidos else None

    async def _requisitos_que_faltan(
        self, foco: _Foco, accion: str, args: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Lo que responde el pack si todavía no se puede pedir la confirmación (adenda 2026-12-22 de ADR-0113).
        Si no se pudo leer, None: la acción que ejecuta vuelve a validar y el recorrido sigue como antes."""
        try:
            falta = await _consultar_requisitos(
                foco, accion, args, self._ctx_requisitos, self._permitidos, _TIMEOUT_RESUMEN_S
            )
            # `inside_of` es para el motor: el `hint` del pack ya se lo dice al modelo.
            return {k: v for k, v in (falta or {}).items() if k != "inside_of"} or None
        except Exception as exc:
            log.warning("motor_requisitos_fallo", accion=accion, error=type(exc).__name__)
            return None

    async def _lineas_del_pack(self, accion: str, args: Mapping[str, Any]) -> list[Any] | None:
        """Las líneas del resumen del pack para esos args; None si el pack respondió sin líneas.
        Lanza `_ResumenFallo` si no se pudo leer: falla, tarda, se pasa de 20 líneas (se perdería
        el total) o trae un monto que no es número."""
        fn = self._resumen_registrado(accion)
        if fn is None:
            return None
        ctx = _contexto_de_herramienta(
            self.conversation_id,
            self.customer_id,
            self.channel,
            f"{self.conversation_id}:resumen",
            en_prueba=self.en_prueba,
        )
        try:
            async with asyncio.timeout(_TIMEOUT_RESUMEN_S):
                lineas = await fn(dict(args), ctx)
        except Exception as exc:
            log.warning("motor_resumen_del_pack_fallo", accion=accion, error=type(exc).__name__)
            raise _ResumenFallo(accion) from exc
        if not lineas:
            return None
        if len(lineas) > _MAX_LINEAS_RESUMEN:
            raise _ResumenFallo(accion)
        for linea in lineas:
            valor = getattr(linea, "valor", None)
            if getattr(linea, "es_monto", False) and (isinstance(valor, bool) or not isinstance(valor, int | float)):
                raise _ResumenFallo(accion)
        return list(lineas)

    async def _lineas_del_resumen(self, foco: _Foco, accion: str, args: Mapping[str, Any]) -> list[Any] | None:
        """El resumen ÚNICO que el cliente confirma (adenda 2026-10-13 de ADR-0113): las líneas del
        pack (plan, total…), después los datos que dio el cliente en esta tarea (en el orden del
        procedimiento: así el correo se confirma aquí, sin pregunta aparte) y al final los
        documentos que acepta. None si el pack no lo pudo armar."""
        from core.mcp.types import DatoDeResumen

        lineas = await self._lineas_del_pack(accion, args)
        if not lineas:
            return None
        propias = [x for x in lineas if not getattr(x, "documento_aceptado", False)]
        documentos = [x for x in lineas if getattr(x, "documento_aceptado", False)]
        ya = {str(getattr(x, "nombre", "")) for x in propias}
        del_cliente = [DatoDeResumen(n, v) for n, v in motor.datos_del_cliente(foco.proc, foco.tarea) if n not in ya]
        return [*propias, *del_cliente, *documentos]

    async def _huella_del_pack(self, foco: _Foco, accion: str, args: Mapping[str, Any]) -> str | None:
        """Huella del resumen que el cliente confirma (HU-AOS-07; con los datos del cliente desde
        la adenda 2026-10-13: si uno cambia después del sí, se pide otro): None si la acción no
        tiene resumen del pack; "" si lo tiene pero no se pudo armar (nunca coincide)."""
        if self._resumen_registrado(accion) is None:
            return None
        lineas = await self._lineas_del_resumen(foco, accion, args)
        return motor.huella_de_resumen(lineas) if lineas else ""

    async def _resumen_del_pack(
        self, foco: _Foco, pendiente: Mapping[str, Any], args_hash: str, peticion: Evento | None
    ) -> Any:
        """El resumen que provee la habilidad de la acción pendiente (HU-AOS-07), leído de su
        estado con los argumentos firmados; `_SIN_RESUMEN_DEL_PACK` si la acción no tiene uno.
        Fail-closed (None → `sin_resumen`): si no se puede armar, si la habilidad ya no está sana o
        si no es el mismo que se ató a la petición (`resumen` de `confirmation_requested`). Con
        resumen del pack no se mezclan los montos de los `claims` del turno: el pack ya leyó el
        total vigente."""
        from core.kernel.confirmacion import Dato

        if pendiente.get("kind") != "action":
            return _SIN_RESUMEN_DEL_PACK
        accion = str(pendiente.get("name") or "")
        if self._resumen_registrado(accion) is None:
            return _SIN_RESUMEN_DEL_PACK
        pedida = self._pedidas.get(args_hash)
        if pedida is None or pedida[0] != accion or not await self._sigue_sano(foco.proc):
            return None
        lineas = await self._lineas_del_resumen(foco, accion, pedida[1])
        atada = str((peticion.data.get("resumen") if peticion is not None else "") or "")
        if not lineas or motor.huella_de_resumen(lineas) != atada:
            return None
        de_pago = frozenset(n for n, slot in foco.proc.slots.items() if slot.dataClass == "payment")
        datos = [
            Dato(
                str(linea.nombre), linea.valor, es_monto=bool(linea.es_monto),
                documento_aceptado=bool(getattr(linea, "documento_aceptado", False)),
            )
            for linea in lineas
            if str(getattr(linea, "nombre", "") or "") and str(linea.nombre) not in de_pago
        ]
        return datos or None

    def _datos_a_confirmar(self, foco: _Foco, pendiente: Mapping[str, Any], args_hash: str) -> list[Any] | None:
        """Los datos del resumen, o None si no hay uno fiel (el turno manda `sin_resumen`)."""
        from core.kernel.confirmacion import Dato, datos_de_args
        from core.mcp.host import mcp_host

        proc, kind, nombre = foco.proc, pendiente.get("kind"), str(pendiente.get("name") or "")
        vals = motor.valores(foco.tarea)
        de_pago = frozenset(n for n, slot in proc.slots.items() if slot.dataClass == "payment")

        def tipo(nombre_dato: str) -> str:
            slot = proc.slots.get(nombre_dato)
            return str(slot.type) if slot is not None else ""

        def de_la_tarea(nombres: Sequence[str]) -> list[Dato]:
            return [Dato(n, vals.get(n), tipo=tipo(n)) for n in nombres if n in proc.slots and n not in de_pago and vals.get(n) is not None]

        args: dict[str, Any] = {}
        if kind == "action":
            pedida = self._pedidas.get(args_hash)
            if pedida is None:
                return None  # sin los args exactos no hay resumen fiel
            accion, args = pedida
            herramienta = mcp_host.get_tool(accion)
            propiedades = ((herramienta.parameters if herramienta is not None else {}) or {}).get("properties") or {}
            # Los argumentos se llaman como los datos: el tipo del dato dice cómo se muestra.
            datos = [replace(d, tipo=tipo(d.nombre)) for d in datos_de_args(args, list(propiedades), de_pago)]
        elif kind == "stage":
            salida = foco.stage.exitWhen
            datos = de_la_tarea([*(salida.slots if salida else []), *(salida.confirmed if salida else [])])
        elif kind == "slot":
            # Un dato no tiene monto: el resumen es solo ese dato (adenda 2026-10-12).
            return de_la_tarea([nombre]) or None
        else:
            return None
        for claim in proc.claims:
            if claim.kind != "amount":
                continue
            for fuente in claim.mustMatch:
                accion_fuente, _, campo = fuente.removeprefix("action:").partition(".")
                if not fuente.startswith("action:") or not campo or accion_fuente not in foco.stage.actions:
                    continue
                montos = {
                    r.get(campo) for r in self._resultados.get(accion_fuente, [])
                    if isinstance(r.get(campo), int | float) and not isinstance(r.get(campo), bool)
                }
                if len(montos) > 1:
                    return None  # dos cotizaciones distintas en el turno: ¿cuál se confirma?
                if not montos:
                    continue  # la fuente no corrió en este turno: el resumen va sin ese monto
                monto = montos.pop()
                if campo in args and args[campo] != monto:
                    return None  # el argumento firmado dice otra cosa que el servidor
                datos = [d for d in datos if d.nombre != campo]
                datos.append(Dato(campo, monto, es_monto=True))
        return datos


def _propiedades(herramienta: Any) -> list[str]:
    """Nombres de las propiedades del schema de una tool (vacío si no existe)."""
    parametros = (getattr(herramienta, "parameters", None) or {}) if herramienta is not None else {}
    return [str(p) for p in (parametros.get("properties") or {})]


def _fuera_de_etapa(foco: _Foco, accion: str) -> str:
    """El error de una acción fuera de la etapa, con lo que falta para salir de ella si el motor lo
    sabe (adenda 2026-10-12): el modelo no tiene que adivinar ni decir que le falta una herramienta."""
    from core.kernel.tarjeta import describir_faltas

    faltas = describir_faltas(foco.proc, foco.stage, foco.tarea)
    if faltas:
        return mensaje("fuera_de_etapa_falta", accion=accion, etapa=foco.stage.id, faltas=faltas)
    return mensaje("fuera_de_etapa", accion=accion, etapa=foco.stage.id)


def _confirmados_por_salida(proc: Procedure) -> frozenset[str]:
    """Datos que alguna etapa exige confirmados para salir (`exitWhen.confirmed`)."""
    return frozenset(n for st in proc.stages if st.exitWhen is not None for n in st.exitWhen.confirmed)


@dataclass(frozen=True)
class ConfirmacionDelTurno:
    """Lo que el turno envía en vez del texto del modelo (HU-AOS-09). `modo` es el de la etapa:
    `interactive_button` va con botón donde el canal lo soporta; `explicit`, solo como texto."""

    confirmacion: Any  # core.kernel.confirmacion.Confirmacion
    modo: str
    # Lo que contestó el modelo a la pregunta del cliente: va antes, en el MISMO mensaje (solo un dato).
    antes: str = ""

    @property
    def texto(self) -> str:
        return f"{self.antes}\n\n{self.confirmacion.texto}" if self.antes else str(self.confirmacion.texto)


def payload_de_confirmacion(tenant_id: uuid.UUID, task_id: uuid.UUID, seq: int, args_hash: str = "") -> str:
    """Id firmado del botón que confirma la petición `seq` de una tarea (lo envía HU-AOS-09)."""
    return motor.payload_boton_confirmar(_secreto(), str(tenant_id), str(task_id), seq, args_hash)


_MAX_INSTANTANEAS = 20


def _datos_de_cierre(proc: Procedure | None) -> frozenset[str]:
    """Datos que el procedimiento declara como respaldo de sus afirmaciones de estado o de link
    (`claims[].requires` y `mustMatch` con `slot:`). Solo esos respaldan un cierre desde el
    estado: un dato de una lectura (`estado_pago = pendiente`) no respalda "tu pago quedó
    registrado" en los turnos siguientes."""
    if proc is None:
        return frozenset()
    datos: set[str] = set()
    for claim in proc.claims:
        if claim.kind == "amount":
            continue
        for fuente in [*claim.mustMatch, *([claim.requires] if claim.requires else [])]:
            if fuente.startswith("slot:"):
                datos.add(fuente.removeprefix("slot:"))
    return frozenset(datos)


async def instantaneas_de_tareas(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    permitidos: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Tareas del episodio en curso para el verificador (ADR-0119, HU-AOS-06), solo datos.

    Son las abiertas y las que cambiaron desde el inicio del episodio (`episode_started_at`).
    Cada una: `procedure_id`, `status`, `slots` (`{nombre: {value, source}}`) y `cierre`:
    si puede respaldar una afirmación de cierre. Solo pueden la tarea en foco y las que se
    completaron después de la última respuesta del asistente (un cierre por evento entre
    turnos): así el pedido de la compra anterior del episodio no respalda "tu pedido quedó
    creado" de la siguiente. Montos y referencias sí salen de todas. Además, solo respaldan
    cierres los datos que una afirmación del procedimiento declara (`respalda_cierre`) y solo si
    el motor gobierna la tarea (su definición está en el binario y su habilidad, habilitada)."""
    fila_conv = (
        await session.execute(
            text(
                "SELECT c.episode_started_at, (SELECT max(o.created_at) FROM messages o "
                "WHERE o.tenant_id = c.tenant_id AND o.conversation_id = c.id AND o.deleted_at IS NULL "
                "AND o.direction = 'outbound') FROM conversations c WHERE c.tenant_id = :t AND c.id = :c"
            ),
            {"t": tenant_id, "c": conversation_id},
        )
    ).first()
    if fila_conv is None:
        return []
    inicio, ultima_respuesta = fila_conv[0], fila_conv[1]
    filtro = ConversationTask.status.in_(state.ABIERTOS)
    if inicio is not None:
        filtro = filtro | (ConversationTask.updated_at >= inicio)
    filas = (
        await session.execute(
            select(ConversationTask)
            .where(
                ConversationTask.tenant_id == tenant_id,
                ConversationTask.conversation_id == conversation_id,
                ConversationTask.parent_task_id.is_(None),
                filtro,
            )
            .order_by(ConversationTask.updated_at.desc(), ConversationTask.id)
            .limit(_MAX_INSTANTANEAS)
        )
    ).scalars().all()
    salida: list[dict[str, Any]] = []
    for fila in filas:
        proc = registro.definicion(fila.procedure_id, fila.procedure_version)
        gobernada = proc is not None and registro.gobernable(proc, permitidos)
        de_cierre = _datos_de_cierre(proc) if gobernada else frozenset()
        en_foco = fila.status == "active" and fila.stack_position == 0
        cerrada_ahora = fila.status == "completed" and (
            ultima_respuesta is None or (fila.completed_at is not None and fila.completed_at > ultima_respuesta)
        )
        salida.append({
            "procedure_id": fila.procedure_id,
            "status": fila.status,
            "cierre": gobernada and (en_foco or cerrada_ahora),
            "slots": {
                str(n): {
                    "value": (m or {}).get("value"),
                    "source": (m or {}).get("source"),
                    "respalda_cierre": str(n) in de_cierre,
                }
                for n, m in (fila.slots or {}).items()
            },
        })
    return salida


def _sin_gobierno(filas: Sequence[ConversationTask], foco: _Foco | None) -> str | None:
    """El procedimiento de la tarea activa en foco que el motor no gobierna, o None (respaldo v2,
    adenda HU-AOS-05)."""
    if foco is not None:
        return None
    return next((f.procedure_id for f in filas if f.status == "active" and f.stack_position == 0), None)


def _nombre_seguro(nombre: Any) -> str:
    """Un nombre de dato que viene del modelo, acotado y sin saltos (va dentro de un mensaje)."""
    return " ".join(str(nombre).split())[:40] or "?"


def _propias(filas: Sequence[Any]) -> frozenset[str]:
    """Procedimientos de las tareas que viajan con un handoff del agente del turno (HU-AOS-20)."""
    from core.kernel.handoff import propias

    return frozenset(f.procedure_id for f in propias(filas, _agente_del_turno_id()))


def _de_otro_agente(fila: Any) -> bool:
    """¿La tarea la sigue otro especialista que el del turno? (HU-AOS-20: una pausada de otro
    agente que se retomó en este turno). Sin release, nunca."""
    turno = _agente_del_turno_id()
    dueno = getattr(fila, "owner_instance_id", None)
    return turno is not None and dueno is not None and dueno != turno


def _tarjeta(
    filas: Sequence[Any],
    sobrantes: Sequence[str] = (),
    opciones: Mapping[str, Sequence[str]] | None = None,
    tambien: Sequence[str] = (),
) -> str:
    """La tarjeta del turno con lo de la pila de tareas (HU-AOS-20): tope de pausadas por
    `maxStack`, los sobrantes y la tarea en foco que sigue otro agente. `opciones`: las recortadas del foco;
    `tambien`: los datos que conviene pedir desde ya."""
    from core.kernel.tarjeta import renderizar_tarjeta
    from core.shared import release_vigente

    foco = next((f for f in filas if f.status == "active" and f.stack_position == 0), None)
    de_otro = (
        release_vigente.nombre_de_agente(foco.owner_instance_id) if foco is not None and _de_otro_agente(foco) else None
    )
    return renderizar_tarjeta(
        [state.proyeccion_de(f) for f in filas],
        procedimientos=registro.definicion,
        rotulos_de=rotulos_de,
        max_en_pausa=release_vigente.max_stack() - 1,
        sobrantes=sobrantes,
        foco_de_otro=de_otro,
        opciones=opciones,
        tambien=tambien,
    )


def _agente_del_turno_id() -> uuid.UUID | None:
    """El especialista que atiende el turno (HU-AOS-15/17): dueño de la tarea que se inicia, así
    el router sabe quién la sigue. None sin release (legacy)."""
    from core.shared import release_vigente

    agente = release_vigente.agente_del_turno()
    if agente is None or release_vigente.efimera():
        # HU-AOS-72: la instancia de la prueba de un borrador no existe en la base (tarea sin dueño).
        return None
    return agente.instance_id


def packs_del_turno(release: Any, agente_en_foco: Any) -> frozenset[str]:
    """Habilidades que puede usar el turno con una release `release/2` (ADR-0118 enmendado, ADR-0190, HU-AOS-63).

    Manda conexión › agente › negocio: lo congelado en la release de la conexión (`release.skills`) acota lo que el
    agente en foco tiene instalado (`agente_en_foco.packs`); lo habilitado en el negocio ya no cuenta. Los plugins
    propios del negocio (`release.tenant_plugins`) siempre entran. Sin agente en foco o sin instalaciones congeladas
    (releases anteriores a ADR-0190) rige la release entera."""
    packs = frozenset((*release.skills, *release.tenant_plugins))
    if agente_en_foco is not None and agente_en_foco.packs is not None:
        packs = (frozenset(release.skills) & agente_en_foco.packs) | frozenset(release.tenant_plugins)
    return packs


async def contexto_del_motor(
    conversation_id: uuid.UUID,
    *,
    customer_id: uuid.UUID,
    channel: str,
    enabled: set[str],
    disabled: set[str],
    herramientas_base: list[Any],
    candidatas: list[Any],
    texto_cliente: str,
    confirmar_tambien: frozenset[str] = frozenset(),
    en_prueba: bool = False,
    concedidas_por_otra: frozenset[str] = frozenset(),
) -> ContextoMotor | None:
    """El motor del turno, o None sin negocio en contexto.

    Abre el episodio (expira las tareas viejas), lee las tareas abiertas, arma la tarjeta
    con las definiciones de los procedimientos y fija la tarea en foco. Fail-closed: un error de
    base o de los playbooks sube por el camino de error del turno."""
    from core.db.session import get_session
    from core.kernel.banderas import banderas_del_negocio
    from core.kernel.episodio import DEFAULT_IDLE_MINUTES, abrir_episodio
    from core.shared import release_vigente

    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        return None
    permitidos = frozenset(set(enabled) - set(disabled))
    comunes: dict[str, Any] = {
        "tenant_id": tenant_id, "conversation_id": conversation_id, "customer_id": customer_id,
        "channel": channel, "herramientas_base": herramientas_base, "candidatas": candidatas,
        "permitidos": permitidos,
    }
    release = release_vigente.vigente()
    if release is not None and release.procedimientos_por_agente is not None:
        # HU-AOS-16: con una release `release/2`, los packs permitidos son los de la release
        # (scope de la conexión) y la oferta es fail-closed por el agente en foco.
        from core.kernel.oferta import declaradas_por

        packs = packs_del_turno(release, release_vigente.agente_del_turno())
        comunes["permitidos"] = frozenset((packs | {CORE_OWNER}) - set(disabled))
        comunes["de_la_release"] = {
            pid: p for pid, p in release.procedimientos.items() if p.version != "0.0.0"
        }
        comunes["packs_de_la_release"] = packs
        # Sin agente en foco (release con solo el Coordinador): fail-closed, solo core y comandos.
        comunes["declaradas_por_el_agente"] = (
            declaradas_por(release_vigente.agente_del_turno()) or frozenset()
        ) | concedidas_por_otra
    await _cancelar_lo_cerrado(tenant_id, conversation_id)
    async with get_session() as session:
        banderas = await banderas_del_negocio(session, tenant_id)
        # Un solo episodio por turno: con release manda su `idleMinutes`.
        await abrir_episodio(
            session,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            idle_minutes=release_vigente.idle_minutes(DEFAULT_IDLE_MINUTES),
        )
        filas = await state.tareas_abiertas(session, tenant_id=tenant_id, conversation_id=conversation_id)
        foco = await _foco(session, tenant_id, conversation_id, comunes["permitidos"])
    cache_de_opciones: CacheDeOpciones = {}
    opciones = await opciones_vigentes(
        foco,
        lambda: _contexto_de_herramienta(conversation_id, customer_id, channel, f"{conversation_id}:resolver"),
        comunes["permitidos"],
        cache_de_opciones,
    )
    cache_de_requisitos: CacheDeRequisitos = {}
    tambien = await requisitos_adelantados(
        foco,
        lambda: _contexto_de_herramienta(
            conversation_id, customer_id, channel, f"{conversation_id}:requisitos", en_prueba=en_prueba
        ),
        comunes["permitidos"],
        cache_de_requisitos,
    )
    tarjeta = _tarjeta(filas, opciones=opciones, tambien=tambien)
    # HU-AOS-19: colaboración A2A del turno (solo con release `release/2` y grafo congelado).
    if "de_la_release" in comunes:
        from core.kernel import decisions
        from core.kernel.handoff import ContextoA2A

        contexto_a2a = ContextoA2A.del_turno(conversation_id)
        if contexto_a2a is not None:
            decisions.anotar_a2a(contexto_a2a.estado)
            comunes["a2a"] = contexto_a2a
    # Si el inbound fue un botón, su título no es un sí escrito: el turno no confirma por texto.
    por_boton = await _tomar_marca_interactivo(tenant_id, conversation_id)
    if por_boton:
        texto_cliente = ""
    del_turno = ContextoMotor(
        procedimientos=registro.disponibles(enabled, disabled), tarjeta=tarjeta,
        foco=foco, texto_cliente=texto_cliente, por_boton=por_boton, seq_al_empezar={f.id: f.last_seq for f in filas},
        confirmar_tambien=confirmar_tambien, abiertas=frozenset(f.procedure_id for f in filas),
        abiertas_propias=_propias(filas), colaboracion=banderas.colaboracion,
        sin_gobierno=_sin_gobierno(filas, foco), opciones=opciones, cache_de_opciones=cache_de_opciones,
        cache_de_requisitos=cache_de_requisitos, **comunes,
    )
    del_turno.en_prueba = en_prueba
    await del_turno.cargar_datos_de_inicio()
    return del_turno


# ---------------------------------------------------------------- entradas sin LLM (consumer)


async def entrada_sin_llm(conversation: Any, fields: Mapping[str, str]) -> None:
    """Datos que el cliente da sin pasar por el LLM (ADR-0113 §1): el botón de confirmación, un
    botón o fila de lista que llena un dato (`setBy: interactive:<prefijo>:`) o el contenido que
    envía (`setBy: content:<tipo>`). Solo fija datos y confirmaciones: el turno avanza.

    Corre en el consumer, después de las políticas y antes del debounce, así el turno (inmediato o
    con debounce) ya ve el dato en la tarjeta. Sin `interactive_id` ni media no consulta nada.
    Best-effort: un fallo se loguea y el turno sigue con el texto de siempre."""
    import json

    interactivo = (fields.get("interactive_id") or "").strip()[:256]
    try:
        media = json.loads(fields.get("media") or "[]")
    except ValueError:
        media = []
    if not interactivo and not media:
        return
    try:
        await _entrada_sin_llm(conversation, interactivo, media if isinstance(media, list) else [])
    except Exception as exc:
        log.warning("motor_entrada_sin_llm_fallo", error=type(exc).__name__)


async def entrada_con_release(conversation: Any, fields: Mapping[str, str]) -> None:
    """`entrada_sin_llm` con la release del turno ya fijada, como la verá el turno que sigue: la tarea puede ir en una
    versión del procedimiento que solo trae su release, y con las definiciones del binario el botón «Confirmar» se
    perdía. La asignación es la misma del turno (sticky, sin router): si la release cambia o se retiró, primero se
    revalidan las tareas y eso vence la petición, así que un botón viejo no confirma nada.

    Solo si hay una tarea abierta: sin ella no hay nada que fijar y el episodio y el dueño los abre el turno. Si no
    queda una release vigente (no se pudo leer, no hay, o su agente está en pausa), el toque solo se anota."""
    from core.db.session import get_session
    from core.kernel.release_del_turno import fijar_release_del_turno
    from core.shared import release_vigente

    interactivo = (fields.get("interactive_id") or "").strip()[:256]
    if not interactivo and (fields.get("media") or "[]") == "[]":
        return
    token = release_vigente.abrir()
    try:
        async with get_session() as s:
            abiertas = await state.tareas_abiertas(s, tenant_id=conversation.tenant_id, conversation_id=conversation.id)
        if abiertas:
            await fijar_release_del_turno(conversation, enrutar=False)
            if release_vigente.vigente() is None:
                log.info("motor_entrada_sin_release", conversation_id=str(conversation.id))
                await _anotar_toque(conversation, interactivo)
                return
        await entrada_sin_llm(conversation, fields)
    except Exception as exc:
        log.warning("motor_entrada_con_release_fallo", error=type(exc).__name__)
        await _anotar_toque(conversation, interactivo)
    finally:
        release_vigente.cerrar(token)


async def _anotar_toque(conversation: Any, interactivo: str) -> None:
    """El payload para las reglas del router (HU-AOS-17) y la marca de que el mensaje fue un botón."""
    if not interactivo:
        return
    from core.kernel.router import guardar_payload

    await guardar_payload(conversation.tenant_id, conversation.id, interactivo)
    await _marcar_interactivo(conversation.tenant_id, conversation.id)


async def _permitidos_sin_llm(tenant_id: uuid.UUID) -> frozenset[str]:
    """Las habilidades que gobiernan fuera del loop: con una release `release/2` fijada, las suyas (como el turno,
    `contexto_del_motor`); sin ella, las del negocio. No se acota al agente en foco: el dueño de la tarea lo decide el
    router, que aquí no corre."""
    from core.shared import release_vigente

    release = release_vigente.vigente()
    if release is None or release.procedimientos_por_agente is None:
        return frozenset(await registro.packs_permitidos(tenant_id))
    from core.plugin_manager import plugin_manager

    rotos = set(await plugin_manager.disabled_plugins_for_tenant(tenant_id))
    return frozenset((packs_del_turno(release, None) | {CORE_OWNER}) - rotos)


async def _entrada_sin_llm(conversation: Any, interactivo: str, media: list[Any]) -> None:
    from core.db.session import get_session
    from core.kernel.episodio import DEFAULT_IDLE_MINUTES, abrir_episodio
    from core.shared import release_vigente

    tenant_id, conversation_id = conversation.tenant_id, conversation.id
    await _anotar_toque(conversation, interactivo)
    permitidos = await _permitidos_sin_llm(tenant_id)
    async with get_session() as s:
        # Primero el episodio (bloquea la conversación y expira lo viejo): un botón tras 12 h no
        # resucita una tarea vencida.
        await abrir_episodio(
            s,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            idle_minutes=release_vigente.idle_minutes(DEFAULT_IDLE_MINUTES),
        )
        await _bloquear_conversacion(s, tenant_id, conversation_id)
        foco = await _foco(s, tenant_id, conversation_id, permitidos)
        if foco is None:
            return
        if interactivo:
            boton = motor.leer_boton_confirmar(interactivo)
            if boton is not None:
                pendiente = foco.tarea.pending_confirmation or {}
                peticion = _evento_por_seq(await _eventos(s, foco), pendiente.get("seq"))
                args_hash = str((peticion.data.get("args_hash") if peticion is not None else "") or "")
                if (
                    boton.task_id == str(foco.fila.id)
                    and pendiente.get("seq") == boton.seq
                    and motor.boton_valido(boton, _secreto(), str(tenant_id), args_hash)
                ):
                    await _confirmar_pendiente(s, foco)
                else:
                    # Sin motivo en el log, un toque que no confirma era invisible (ciclo de test
                    # del 2026-10-23). Solo ids y banderas, nunca la firma ni el secreto.
                    log.warning(
                        "motor_boton_confirmar_rechazado",
                        task_id=str(foco.fila.id),
                        misma_tarea=boton.task_id == str(foco.fila.id),
                        seq_boton=boton.seq,
                        seq_pendiente=pendiente.get("seq"),
                        hay_peticion=peticion is not None,
                    )
                    if boton.task_id == str(foco.fila.id):
                        await _renovar_peticion(s, foco, peticion, pendiente)
                return
            par = motor.dato_de_boton(foco.proc, interactivo)
            if par is not None:
                await _dato_interactivo(s, foco, conversation, *par, permitidos=permitidos)
        for item in media[:5]:
            if not isinstance(item, Mapping):
                continue
            tipo = motor.tipo_de_contenido(str(item.get("type") or ""))
            nombre = motor.dato_de_contenido(foco.proc, foco.tarea, tipo) if tipo else None
            if nombre is None:
                continue
            slot = foco.proc.slots[nombre]
            valor, rechazo = motor.validar_valor(slot, {"media_id": str(item.get("id") or ""), "mime": str(item.get("type") or "")})
            if rechazo is not None:
                continue
            fila = await _registrar(
                s, foco.fila, "slot_set",
                {"slot": nombre, "value": valor, "source": f"content:{tipo}", "data_class": slot.dataClass}, "kernel",
            )
            foco = _Foco(fila=fila, tarea=state.proyeccion_de(fila), proc=foco.proc, stage=foco.stage)


async def _dato_interactivo(
    s: AsyncSession, foco: _Foco, conversation: Any, nombre: str, valor: str, *, permitidos: frozenset[str]
) -> None:
    slot = foco.proc.slots[nombre]
    ctx = _contexto_de_herramienta(conversation.id, conversation.customer_id, conversation.channel, f"{conversation.id}:resolver")
    datos = motor.valores(foco.tarea)
    if slot.candidates is not None:
        fuente = slot.candidates.source
        if fuente.startswith("resolver:"):
            r = registro.resolver(fuente.removeprefix("resolver:"), permitidos)
            try:
                async with asyncio.timeout(_TIMEOUT_RESOLVER_S):
                    opciones = await r.candidatos(ctx, dict(datos)) if r is not None and r.candidatos else None
            except Exception as exc:
                log.warning("motor_candidatos_fallo", procedure_id=foco.proc.id, error=type(exc).__name__)
                opciones = None
        else:
            opciones = motor.ultimos_candidatos(await _eventos(s, foco), nombre)
        if opciones is None or valor not in {str(o) for o in opciones}:
            log.info("motor_opcion_no_ofrecida", procedure_id=foco.proc.id, dato=nombre)
            return
    v, error = await _validar_dato(foco.proc, nombre, slot, valor, ctx, datos, permitidos)
    if error is not None:
        log.info("motor_dato_interactivo_rechazado", procedure_id=foco.proc.id, dato=nombre)
        return
    previo = _previo(foco.tarea, nombre, v)
    if previo is not None and motor.datos_congelados(foco.proc, await _eventos(s, foco)):
        log.info("motor_dato_interactivo_congelado", procedure_id=foco.proc.id, dato=nombre)
        return
    fila = await _registrar(
        s, foco.fila, "slot_set",
        {"slot": nombre, "value": v, "source": slot.setBy, "data_class": slot.dataClass}, "kernel",
    )
    if previo is not None:
        foco = _Foco(fila=fila, tarea=state.proyeccion_de(fila), proc=foco.proc, stage=foco.stage)
        await _invalidar_y_retroceder(s, foco, {nombre: previo}, {nombre})


# ---------------------------------------------------------------- cierre por evento (worker)


async def cerrar_por_evento(
    session: AsyncSession, tenant_id: uuid.UUID, topic: str, payload: Mapping[str, Any]
) -> int:
    """Completa la tarea abierta cuyo procedimiento declara el evento y que el evento correlaciona
    por las claves del topic (`CLAVES_DE_CORRELACION`, `motor.correlaciona`). En la sesión del
    despachador del outbox: si falla, el evento se reintenta; una tarea ya cerrada se salta
    (idempotente). Si el evento correlaciona con tareas de más de una conversación, no cierra
    ninguna (ambiguo). Costo cero si ningún procedimiento registrado declara el topic.
    Devuelve cuántas cerró."""
    from core.shared.events import CLAVES_DE_CORRELACION

    claves = CLAVES_DE_CORRELACION.get(topic)
    procs = registro.con_evento(topic) if claves else {}
    if not procs or not claves:
        return 0
    # Solo las tareas con el MISMO valor en alguna clave (HU-AOS-07): las que esperan un pago
    # viven horas y muchas abiertas del negocio no pueden tapar la del evento. `correlaciona`
    # sigue siendo el filtro final (dato del procedimiento fijado por una acción).
    por_valor = [
        ConversationTask.slots[nombre]["value"].astext == str(payload[nombre])
        for nombre in claves
        if payload.get(nombre) is not None and len(str(payload[nombre])) <= 200
    ]
    if not por_valor:
        return 0
    filas = (
        await session.execute(
            select(ConversationTask)
            .where(
                ConversationTask.tenant_id == tenant_id,
                ConversationTask.status.in_(state.ABIERTOS),
                ConversationTask.procedure_id.in_(list(procs)),
                or_(*por_valor),
            )
            .order_by(ConversationTask.conversation_id, ConversationTask.id)
            .limit(50)
        )
    ).scalars().all()
    candidatas: list[tuple[uuid.UUID, uuid.UUID, Procedure]] = []
    for fila in filas:
        tarea = state.proyeccion_de(fila)
        proc = registro.definicion(tarea.procedure_id, tarea.procedure_version)
        if proc is not None and motor.correlaciona(proc, tarea, payload, claves):
            candidatas.append((fila.conversation_id, fila.id, proc))
    if not candidatas:
        return 0
    permitidos = await registro.packs_permitidos(tenant_id)
    candidatas = [c for c in candidatas if registro.gobernable(c[2], permitidos)]
    if len({c[0] for c in candidatas}) > 1:
        log.warning("motor_evento_ambiguo", topic=topic, conversaciones=len({c[0] for c in candidatas}))
        return 0
    cerradas = 0
    for conversation_id, task_id, proc in candidatas:  # ordenadas: conversación → tareas
        await _bloquear_conversacion(session, tenant_id, conversation_id)
        fila = (
            await session.execute(
                select(ConversationTask).where(
                    ConversationTask.tenant_id == tenant_id, ConversationTask.id == task_id
                )
            )
        ).scalar_one()
        await session.refresh(fila)
        if fila.status not in state.ABIERTOS:
            continue
        evento = next(e for e in proc.completion.events if e.split(".", 1)[1] == topic) if proc.completion else topic
        fila = await state.registrar(
            session, tenant_id=tenant_id, conversation_id=conversation_id, task_id=task_id,
            tipo="completed", data={"reason": "evento", "event": evento}, actor="kernel",
        )
        await _devolver_control(session, fila, proc)
        cerradas += 1
    if cerradas:
        log.info("motor_tareas_cerradas_por_evento", topic=topic, count=cerradas)
    return cerradas
