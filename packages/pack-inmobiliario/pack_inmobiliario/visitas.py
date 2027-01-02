"""Visitas con el asesor del inmueble (HU-INMO-19, ADR-0156, ADR-0159, design.md «Acciones del pack»).

El cliente agenda, reprograma o cancela la visita a un inmueble que el asistente ya le mostró, en un horario REAL de la agenda
del asesor que lo lleva. La agenda es una capacidad del core (`core.scheduling`, ADR-0159): el pack no importa pack-calendar ni
deja que el modelo llame dos tools; hace UNA escritura determinista y guarda su propia fila (`pack_inmobiliario_visitas`).

Reglas (todas del servidor; el modelo no elige ids ni horas):

- **Inmueble mostrado.** `indice` es la posición en la lista que el servidor guardó de la conversación (`desplazamiento.mostrados`).
- **Horario ofrecido.** `inmo_disponibilidad_visita` guarda en Redis los horarios que ofreció (por inmueble, o por visita al
  reprogramar). Agendar o reprogramar solo acepta el NÚMERO de uno de ellos; un choque reescribe la lista con las alternativas.
- **Solo sus visitas.** Reprogramar y cancelar solo ven las visitas con el `customer_id` del `ToolContext`.
- **Idempotencia.** El id de la visita sale de la clave de la llamada: reintentar la misma llamada devuelve la misma visita (la
  capacidad repite la reserva ya hecha y el alta de la fila es por `reserva_ref`).
- **Dirección.** Tras agendar se revela según `revelar_direccion` (`ficha.puede_ver_direccion`); la fila solo anota CUÁNDO.

Los recordatorios los manda pack-calendar sobre la cita (`recordatorios_horas` de su configuración). El asesor que cambia o
cancela la cita en la Agenda se refleja aquí con `al_cambiar_cita` (`appointment.changed`, ADR-0159 §4).
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from core.db.session import get_session
from core.mcp.types import ToolContext
from core.memory.working import get_redis
from core.scheduling import (
    RESPALDA_AGENDA,
    RESPALDA_AGENDADA,
    RESPALDA_CANCELADA,
    RESPALDA_CITA_EXISTENTE,
    RESPALDA_DISPONIBILIDAD,
    RESPALDA_REAGENDADA,
    SchedulingError,
    scheduling_registry,
)
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from core.shared.tiempo_negocio import zona_del_negocio
from pack_inmobiliario import desplazamiento, ficha
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.inventario import listar_asesores
from pack_inmobiliario.models import ESTADOS_VISITA_ACTIVA, Inmueble, Visita
from pack_inmobiliario.suprimir import clave_redis

log = get_logger(__name__)

# Quien reserva en la agenda (el id del pack): compone la `referencia` de la cita. Igual a `module.PLUGIN_ID`.
SOLICITANTE = "pack_inmobiliario"
PREFIJO_FILA = "vis:"
CLAVE_HORARIOS = "visita_horarios"
CLAVE_ULTIMA_OFERTA = "visita_ultima_oferta"
TTL_HORARIOS_S = (
    21_600  # 6 h: un horario ofrecido envejece rápido; la reserva igual revalida el choque
)
POR_DIA = 3  # horarios por día en la lista: que no se llene con un solo día
_MAX_TITULO_FILA = 24
EVENTO_AGENDADA = "inmobiliario.visita_agendada"
EVENTO_REPROGRAMADA = "inmobiliario.visita_reprogramada"
EVENTO_CANCELADA = "inmobiliario.visita_cancelada"

_DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_MESES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)  # fmt: skip

_AVISO_CONFIRMACION = (
    "El servidor agrega al final de tu respuesta la confirmación con la fecha y, si corresponde, la dirección exacta: "
    "no la repitas ni la inventes. Dile al cliente solo una frase corta de cierre."
)
_AVISO_HORARIOS = (
    "Al cliente le llegó la lista de horarios (o van numerados abajo). Pídele que elija uno. Cuando elija, llama la "
    "acción con el NÚMERO de `horario`: nunca con una hora que no esté en esta lista."
)


class VisitaError(Exception):
    """Rechazo de negocio con un `code` estable; la tool lo devuelve como resultado (no es una excepción para el modelo)."""

    def __init__(self, code: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.code = code
        self.mensaje = mensaje


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


def _rechazo(codigo: str, mensaje: str, **extra: Any) -> dict[str, Any]:
    """`error` falso → `_ok` falso: no respalda un «quedó agendada» del modelo (el verificador del core lo ve)."""
    # Sin nada que respalde, la clave deja constancia de que se intentó: «no pude agendarla» es verdad.
    return {"estado": codigo, "error": codigo, "mensaje": mensaje, RESPALDA_AGENDA: [], **extra}


# ------------------------------------------------------------------------------------------------ texto
def fecha_texto(momento: datetime) -> str:
    """«sábado 12 de diciembre» en la hora local del propio `datetime`."""
    return f"{_DIAS[momento.weekday()]} {momento.day} de {_MESES[momento.month - 1]}"


def hora_texto(momento: datetime) -> str:
    """«10:00 a. m.», «3:30 p. m.»."""
    sufijo = "a. m." if momento.hour < 12 else "p. m."
    hora = momento.hour % 12 or 12
    return f"{hora}:{momento.minute:02d} {sufijo}"


def etiqueta(momento: datetime) -> str:
    return f"{fecha_texto(momento)} a las {hora_texto(momento)}"


def titulo_fila(momento: datetime) -> str:
    """Título de la fila de la lista (WhatsApp admite 24 caracteres): «Sáb 12 dic · 10:00 a. m.»."""
    return f"{_DIAS[momento.weekday()][:3].capitalize()} {momento.day} {_MESES[momento.month - 1][:3]} · {hora_texto(momento)}"[
        :_MAX_TITULO_FILA
    ]


def _fecha_opcional(valor: object) -> date | None:
    try:
        return date.fromisoformat(str(valor)[:10]) if valor else None
    except ValueError:
        return None


# ------------------------------------------------------------------------------------------------ horarios ofrecidos (Redis)
def _clave(conversacion: uuid.UUID) -> str:
    return clave_redis(_tenant(), conversacion, CLAVE_HORARIOS)


async def _guardar_ofrecidos(
    conversacion: uuid.UUID, objetivo: uuid.UUID, horarios: list[datetime]
) -> None:
    """Los horarios ofrecidos para `objetivo` (un inmueble para agendar, una visita para reprogramar). Reemplaza los anteriores
    de ese objetivo y deja los de los demás."""
    redis = get_redis()
    crudo = await redis.get(_clave(conversacion))
    try:
        todos = json.loads(crudo) if crudo else {}
    except (TypeError, ValueError):
        todos = {}
    todos[str(objetivo)] = [h.isoformat() for h in horarios]
    await redis.set(_clave(conversacion), json.dumps(todos), ex=TTL_HORARIOS_S)


async def ofrecidos(conversacion: uuid.UUID, objetivo: uuid.UUID) -> list[datetime]:
    crudo = await get_redis().get(_clave(conversacion))
    if not crudo:
        return []
    try:
        brutos = json.loads(crudo).get(str(objetivo)) or []
        return [datetime.fromisoformat(str(h)) for h in brutos]
    except (TypeError, ValueError, AttributeError):
        return []


@dataclass(frozen=True)
class Oferta:
    """La última lista de horarios que se le ofreció al cliente y de qué era."""

    accion: str  # `agendar` o `reprogramar`
    argumentos: dict[str, Any]  # con qué se pidió: `indice`, `perdida` o `visita`
    horarios: list[datetime]


def _oferta(arguments: dict[str, Any], horarios: list[datetime]) -> dict[str, Any]:
    if arguments.get("visita") is not None:
        accion, claves = "reprogramar", ("visita",)
    else:
        accion, claves = "agendar", ("perdida",) if arguments.get("perdida") is True else ("indice",)
    return {
        "accion": accion,
        "argumentos": {k: arguments[k] for k in claves if arguments.get(k) is not None},
        "horarios": [h.isoformat() for h in horarios],
    }


async def ultima_oferta(context: ToolContext) -> Oferta | None:
    if context.sandbox is not None:
        cruda = await context.sandbox.leer(_OFRECIDOS_EN_PRUEBA, "ultimos")
    else:
        guardada = await get_redis().get(clave_redis(_tenant(), context.conversation_id, CLAVE_ULTIMA_OFERTA))
        cruda = json.loads(guardada) if guardada else None
    if not cruda or "accion" not in cruda:
        return None
    return Oferta(cruda["accion"], dict(cruda["argumentos"]), [datetime.fromisoformat(h) for h in cruda["horarios"]])


def elegir_horario(horarios: list[datetime], numero: object) -> datetime | None:
    """El horario número N (1..n) de los OFRECIDOS; `None` si N no corresponde a ninguno. Nunca interpreta una hora."""
    if isinstance(numero, bool):
        return None
    try:
        n = int(numero)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None
    return horarios[n - 1] if 1 <= n <= len(horarios) else None


def repartir(libres: list[datetime], tope: int, por_dia: int = POR_DIA) -> list[datetime]:
    """Hasta `tope` horarios, cronológicos y con a lo sumo `por_dia` por día, para que la lista no sea un solo día."""
    elegidos: list[datetime] = []
    cuenta: dict[date, int] = {}
    for h in sorted(libres):
        if cuenta.get(h.date(), 0) >= por_dia:
            continue
        cuenta[h.date()] = cuenta.get(h.date(), 0) + 1
        elegidos.append(h)
        if len(elegidos) >= tope:
            break
    return elegidos


# ------------------------------------------------------------------------------------------------ lectura
@dataclass(frozen=True)
class VisitaVista:
    id: uuid.UUID
    inmueble_id: uuid.UUID
    titulo: str
    asesor_admin_id: uuid.UUID | None
    inicio: datetime
    fin: datetime
    estado: str
    reserva_ref: str


def _titulo(i: Inmueble) -> str:
    return (i.titulo or "").strip() or f"{i.tipo.capitalize()} {i.codigo}"


def _vista(v: Visita, inmueble: Inmueble | None, zona: ZoneInfo) -> VisitaVista:
    """Las horas quedan en la zona del negocio: es la que se le dice al cliente."""
    return VisitaVista(
        id=v.id,
        inmueble_id=v.inmueble_id,
        titulo=_titulo(inmueble) if inmueble is not None else "el inmueble",
        asesor_admin_id=v.asesor_admin_id,
        inicio=v.inicio.astimezone(zona),
        fin=v.fin.astimezone(zona),
        estado=v.estado,
        reserva_ref=v.reserva_ref,
    )


async def visitas_activas_del_cliente(customer_id: uuid.UUID, zona: ZoneInfo) -> list[VisitaVista]:
    """Las visitas vivas (agendada o reprogramada) de ESTE cliente, por fecha. Nunca las de otro cliente del negocio."""
    tenant_id = _tenant()
    async with get_session() as session:
        filas = (
            await session.execute(
                select(Visita, Inmueble)
                .join(
                    Inmueble,
                    (Inmueble.tenant_id == Visita.tenant_id) & (Inmueble.id == Visita.inmueble_id),
                )
                .where(
                    Visita.tenant_id == tenant_id,
                    Visita.customer_id == customer_id,
                    Visita.estado.in_(ESTADOS_VISITA_ACTIVA),
                    Visita.deleted_at.is_(None),
                )
                .order_by(Visita.inicio, Visita.id)
            )
        ).all()
    return [_vista(v, i, zona) for v, i in filas]


async def tiene_visita(customer_id: uuid.UUID, inmueble_id: uuid.UUID) -> bool:
    """¿Este cliente tiene (o tuvo y se realizó) una visita a ESTE inmueble? Lo que habilita la dirección exacta."""
    async with get_session() as session:
        return (
            await session.execute(
                select(Visita.id)
                .where(
                    Visita.tenant_id == _tenant(),
                    Visita.customer_id == customer_id,
                    Visita.inmueble_id == inmueble_id,
                    Visita.estado.in_((*ESTADOS_VISITA_ACTIVA, "realizada")),
                    Visita.deleted_at.is_(None),
                )
                .limit(1)
            )
        ).first() is not None


async def _inmueble(inmueble_id: uuid.UUID) -> Inmueble | None:
    async with get_session() as session:
        return (
            await session.execute(
                select(Inmueble).where(
                    Inmueble.tenant_id == _tenant(),
                    Inmueble.id == inmueble_id,
                    Inmueble.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()


async def _inmueble_mostrado(
    arguments: dict[str, Any], context: ToolContext
) -> tuple[Inmueble | None, dict[str, Any] | None]:
    """El inmueble PUBLICADO de los que el asistente le mostró al cliente, por su número. Devuelve (inmueble, None) o (None, rechazo)."""
    if arguments.get("perdida") is True:
        return await _inmueble_perdido(context)
    lista = await desplazamiento.mostrados(context.conversation_id)
    if not lista:
        return None, _rechazo(
            "sin_inmuebles_mostrados",
            "Aún no le has mostrado inmuebles al cliente. Búscalos primero y vuelve a llamar con el número que ve en la lista.",
        )
    ids, _ = desplazamiento.elegir_por_indice([arguments.get("indice")], lista)
    if not ids:
        return None, _rechazo(
            "indice_no_mostrado",
            "Ese número no corresponde a un inmueble que le hayas mostrado al cliente en esta conversación. Búscalo primero.",
        )
    inmueble = await _inmueble(ids[0])
    if inmueble is None or inmueble.estado_comercial != "publicado":
        return None, _rechazo(
            "no_disponible",
            "Ese inmueble ya no está publicado. Díselo al cliente sin dar ningún dato suyo y ofrécele buscar otras opciones.",
        )
    return inmueble, None


DIAS_PARA_REPROGRAMAR = 14  # cuánto vale el ofrecimiento de reprogramar tras no asistir (HU-INMO-21)


async def _inmueble_perdido(context: ToolContext) -> tuple[Inmueble | None, dict[str, Any] | None]:
    """El inmueble de la visita a la que el cliente NO asistió, si todavía se le puede reprogramar (HU-INMO-21: «una sola vez»).

    Vale si la visita quedó `no_asistio` con `reprogramacion_ofrecida_at` (solo la primera falta de ese cliente a ese inmueble la
    marca), dentro de `DIAS_PARA_REPROGRAMAR` y sin otra visita al mismo inmueble creada después. Sale del cliente del
    `ToolContext`, no de un argumento."""
    tenant_id = _tenant()
    desde = datetime.now(UTC) - timedelta(days=DIAS_PARA_REPROGRAMAR)
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Visita)
                .where(
                    Visita.tenant_id == tenant_id,
                    Visita.customer_id == context.customer_id,
                    Visita.estado == "no_asistio",
                    Visita.reprogramacion_ofrecida_at.is_not(None),
                    Visita.reprogramacion_ofrecida_at >= desde,
                    Visita.deleted_at.is_(None),
                )
                .order_by(Visita.reprogramacion_ofrecida_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if fila is None:
            return None, _rechazo(
                "sin_visita_perdida",
                "El cliente no tiene una visita perdida que se pueda reprogramar (se ofrece una sola vez). Si quiere visitar un "
                "inmueble, búscalo y usa su número.",
            )
        nueva = (
            await session.execute(
                select(Visita.id)
                .where(
                    Visita.tenant_id == tenant_id,
                    Visita.customer_id == context.customer_id,
                    Visita.inmueble_id == fila.inmueble_id,
                    Visita.created_at > fila.reprogramacion_ofrecida_at,
                    Visita.deleted_at.is_(None),
                )
                .limit(1)
            )
        ).first()
    if nueva is not None:
        return None, _rechazo(
            "reprogramacion_usada",
            "Ese cliente ya reprogramó la visita que perdió. Un asesor puede coordinar otra; escala si la pide.",
        )
    inmueble = await _inmueble(fila.inmueble_id)
    if inmueble is None or inmueble.estado_comercial != "publicado":
        return None, _rechazo(
            "no_disponible",
            "Ese inmueble ya no está publicado. Díselo al cliente sin dar ningún dato suyo y ofrécele buscar otras opciones.",
        )
    return inmueble, None


# ------------------------------------------------------------------------------------------------ agenda
async def _agenda(context: ToolContext) -> Any:
    """La agenda del negocio acotada a este pack; `VisitaError` si el negocio no tiene proveedor de agenda."""
    agenda = await scheduling_registry.para(solicitante=SOLICITANTE)
    if agenda is None:
        raise VisitaError(
            "agenda_no_disponible",
            "La agenda de visitas no está disponible; coordina con el equipo.",
        )
    return agenda


async def _hay_equipo() -> bool:
    """¿El negocio registró asesores? Sin ninguno lo atiende una sola persona: las visitas van a la agenda principal
    (`admin_id=None`, ADR-0159). Con equipo, un inmueble sin asesor lo coordina una persona, como siempre."""
    return bool(await listar_asesores(solo_activos=False))


def _error_agenda(exc: SchedulingError) -> dict[str, Any]:
    mensajes = {
        "sin_agenda_del_asesor": "El asesor de este inmueble aún no tiene una agenda para visitas: dile al cliente que un asesor lo contactará.",
        "agenda_ambigua": "La agenda del asesor no está bien configurada: dile al cliente que un asesor lo contactará.",
        "agenda_no_interna": "La agenda de este asesor no admite agendar por el chat: dile al cliente que un asesor lo contactará.",
    }
    return _rechazo(
        exc.code,
        mensajes.get(
            exc.code, "No se pudo usar la agenda del asesor; no agendes. Un asesor lo contactará."
        ),
    )


async def _enviar_lista(
    context: ToolContext, config: InmobiliarioConfig, horarios: list[datetime]
) -> bool:
    """Manda la lista de horarios al cliente (ids opacos `vis:N`); donde no hay listas, sale numerada en texto."""
    from core.gateway.sender import send_interactive_to_conversation

    filas = [
        {"id": f"{PREFIJO_FILA}{n}", "title": titulo_fila(h), "description": ""}
        for n, h in enumerate(horarios, start=1)
    ]
    texto = (
        config.texto_lista_horarios
        + "\n"
        + "\n".join(f"{n}. {etiqueta(h)}" for n, h in enumerate(horarios, start=1))
    )
    try:
        return await send_interactive_to_conversation(
            context.conversation_id,
            {
                "type": "list",
                "body": config.texto_lista_horarios,
                "button": config.boton_lista_horarios,
                "rows": filas,
            },
            fallback_text=texto,
            client_message_id=f"visita-horarios:{context.idempotency_key}",
        )
    except IntegrityError as exc:
        # Dos llamadas con la misma clave a la vez: la otra ya encoló la lista.
        if "uq_messages_tenant_client_message_id" not in str(exc.orig):
            raise
        return True


async def _ofrecer(
    context: ToolContext,
    config: InmobiliarioConfig,
    objetivo: uuid.UUID,
    horarios: list[datetime],
    arguments: dict[str, Any],
    **extra: Any,
) -> dict[str, Any]:
    """Guarda lo ofrecido, manda la lista y devuelve al modelo solo números y etiquetas del servidor."""
    await _guardar_ofrecidos(context.conversation_id, objetivo, horarios)
    await get_redis().set(
        clave_redis(_tenant(), context.conversation_id, CLAVE_ULTIMA_OFERTA),
        json.dumps(_oferta(arguments, horarios)),
        ex=TTL_HORARIOS_S,
    )
    enviada = await _enviar_lista(context, config, horarios)
    return {
        "horarios": [{"n": n, "etiqueta": etiqueta(h)} for n, h in enumerate(horarios, start=1)],
        "lista_enviada": enviada,
        "mensaje": _AVISO_HORARIOS,
        RESPALDA_AGENDA: [RESPALDA_DISPONIBILIDAD],
        **extra,
    }


# ------------------------------------------------------------------------------------------------ disponibilidad
def _rango(
    config: InmobiliarioConfig, zona: ZoneInfo, desde_txt: object, hasta_txt: object
) -> tuple[datetime, datetime]:
    """Ventana de búsqueda: desde ahora (o el día pedido) hasta `dias_ventana_visitas`; lo que pida el cliente se recorta aquí."""
    ahora = datetime.now(zona)
    tope = ahora.date() + timedelta(days=config.dias_ventana_visitas)
    dia_desde = min(max(_fecha_opcional(desde_txt) or ahora.date(), ahora.date()), tope)
    dia_hasta = min(max(_fecha_opcional(hasta_txt) or tope, dia_desde), tope)
    desde = max(datetime.combine(dia_desde, time.min, tzinfo=zona), ahora)
    hasta = datetime.combine(dia_hasta, time.max, tzinfo=zona)
    return desde, hasta


async def disponibilidad(
    arguments: dict[str, Any], context: ToolContext, config: InmobiliarioConfig
) -> dict[str, Any]:
    """Horarios libres de la agenda del asesor del inmueble (o de la visita que se quiere mover)."""
    zona = await zona_del_negocio()
    try:
        if arguments.get("visita") is not None:
            visita, rechazo = await _resolver_visita(arguments.get("visita"), context, config)
            if visita is None:
                return rechazo or {}
            objetivo, asesor, inmueble_id = visita.id, visita.asesor_admin_id, visita.inmueble_id
            titulo = visita.titulo
        else:
            inmueble, rechazo = await _inmueble_mostrado(arguments, context)
            if inmueble is None:
                return rechazo or {}
            objetivo, asesor, inmueble_id, titulo = (
                inmueble.id,
                inmueble.asesor_admin_id,
                inmueble.id,
                _titulo(inmueble),
            )
            if (
                await _visita_del_cliente_al_inmueble(
                    context.customer_id, inmueble_id, zona
                )
                is not None
            ):
                return _rechazo(
                    "ya_tiene_visita",
                    "El cliente ya tiene una visita agendada a este inmueble. Si quiere cambiarla, usa `visita` en lugar de `indice`.",
                )
        if asesor is None and arguments.get("visita") is None and await _hay_equipo():
            return _rechazo(
                "sin_asesor",
                "Este inmueble no tiene un asesor asignado: no ofrezcas horarios. Dile al cliente que un asesor lo contactará "
                "para coordinar la visita y escala la conversación.",
            )
        agenda = await _agenda(context)
        desde, hasta = _rango(config, zona, arguments.get("desde"), arguments.get("hasta"))
        libres = await agenda.disponibilidad(asesor, desde, hasta, config.duracion_visita_min)
    except VisitaError as exc:
        return _rechazo(exc.code, exc.mensaje)
    except SchedulingError as exc:
        return _error_agenda(exc)
    horarios = repartir(libres, config.max_horarios_visita)
    if not horarios:
        return _rechazo(
            "sin_horarios",
            f"El asesor no tiene horarios libres en los próximos {config.dias_ventana_visitas} días. No inventes uno: dile al "
            "cliente que un asesor lo contactará para coordinar y escala la conversación.",
            **{RESPALDA_AGENDA: [RESPALDA_DISPONIBILIDAD]},
        )
    return {
        "estado": "ok",
        "inmueble": titulo,
        **await _ofrecer(context, config, objetivo, horarios, arguments),
    }


_OFRECIDOS_EN_PRUEBA = "visita_horarios"


async def ofrecidos_en_prueba(context: ToolContext) -> list[datetime]:
    """Los últimos horarios de ejemplo que ofreció la prueba del panel."""
    guardado = await context.sandbox.leer(_OFRECIDOS_EN_PRUEBA, "ultimos") if context.sandbox is not None else None
    return [datetime.fromisoformat(h) for h in (guardado or {}).get("horarios", [])]


async def disponibilidad_simulada(
    arguments: dict[str, Any], context: ToolContext, config: InmobiliarioConfig
) -> dict[str, Any]:
    """Prueba del panel: horarios de ejemplo en horas de oficina del día pedido (o de mañana), sin leer la agenda de nadie."""
    zona = await zona_del_negocio()
    ahora = datetime.now(zona)
    desde, _ = _rango(config, zona, arguments.get("desde"), arguments.get("hasta"))
    dia = max(desde.date(), ahora.date() + timedelta(days=1))
    horarios = [datetime.combine(dia, time(hora), tzinfo=zona) for hora in (9, 10, 15)]
    if context.sandbox is not None:
        await context.sandbox.guardar(_OFRECIDOS_EN_PRUEBA, "ultimos", _oferta(arguments, horarios))
    return {
        "estado": "ok",
        "simulado": True,
        "horarios": [{"n": n, "etiqueta": etiqueta(h)} for n, h in enumerate(horarios, start=1)],
        "mensaje": _AVISO_HORARIOS,
        RESPALDA_AGENDA: [RESPALDA_DISPONIBILIDAD],
    }


# ------------------------------------------------------------------------------------------------ visitas del cliente
async def _visita_del_cliente_al_inmueble(
    customer_id: uuid.UUID, inmueble_id: uuid.UUID, zona: ZoneInfo
) -> VisitaVista | None:
    return next(
        (
            v
            for v in await visitas_activas_del_cliente(customer_id, zona)
            if v.inmueble_id == inmueble_id
        ),
        None,
    )


async def _resolver_visita(
    numero: object, context: ToolContext, config: InmobiliarioConfig
) -> tuple[VisitaVista | None, dict[str, Any] | None]:
    """La visita que el cliente quiere cambiar, SOLO entre las suyas. Sin número y con una sola, esa; con varias, que elija."""
    propias = await visitas_activas_del_cliente(context.customer_id, await zona_del_negocio())
    if not propias:
        return None, _rechazo("sin_visitas", "El cliente no tiene visitas agendadas con nosotros.")
    if numero is None and len(propias) == 1:
        return propias[0], None
    if isinstance(numero, bool):
        numero = None
    try:
        n = int(numero) if numero is not None else None  # type: ignore[call-overload]
    except (TypeError, ValueError):
        n = None
    if n is not None and 1 <= n <= len(propias):
        return propias[n - 1], None
    return None, {
        "estado": "elegir_visita",
        "visitas": [
            {"n": i, "inmueble": v.titulo, "cuando": etiqueta(v.inicio)}
            for i, v in enumerate(propias, start=1)
        ],
        "mensaje": "El cliente tiene varias visitas: pregúntale cuál (por el inmueble o la fecha) y vuelve a llamar con su `visita`.",
    }


def _reserva_inicio(reserva: dict[str, Any]) -> tuple[datetime, datetime]:
    return datetime.fromisoformat(str(reserva["inicio"])), datetime.fromisoformat(
        str(reserva["fin"])
    )


async def _choque(
    context: ToolContext,
    config: InmobiliarioConfig,
    objetivo: uuid.UUID,
    agenda: Any,
    asesor: uuid.UUID | None,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Ese horario se ocupó entre la oferta y la confirmación: se vuelve a consultar la agenda y se reemplaza lo ofrecido.
    Se pide la disponibilidad (con zona) y no se interpretan las alternativas `HH:MM` del choque: así la hora nunca depende
    de una zona supuesta aquí."""
    desde, hasta = _rango(config, await zona_del_negocio(), None, None)
    try:
        libres = await agenda.disponibilidad(asesor, desde, hasta, config.duracion_visita_min)
    except SchedulingError as exc:
        return _error_agenda(exc)
    horarios = repartir(libres, config.max_horarios_visita)
    if not horarios:
        return _rechazo(
            "sin_horarios",
            "Ese horario se ocupó y no quedan alternativas cercanas: dile al cliente que un asesor lo contactará y escala.",
            **{RESPALDA_AGENDA: [RESPALDA_DISPONIBILIDAD]},
        )
    return {
        "estado": "choque",
        "error": "choque",  # no respalda «quedó agendada»: nada se agendó
        **await _ofrecer(context, config, objetivo, horarios, arguments),
        "mensaje": "Ese horario se acaba de ocupar. " + _AVISO_HORARIOS,
    }


# ------------------------------------------------------------------------------------------------ agendar
def _visita_id(context: ToolContext) -> uuid.UUID:
    """El id de la visita sale de la clave de la llamada: reintentar la misma llamada no abre otra visita."""
    return uuid.uuid5(_tenant(), f"visita:{context.idempotency_key}")


async def _registrar_oportunidad(
    visita_id: uuid.UUID, inmueble_id: uuid.UUID, context: ToolContext, referencia: str
) -> None:
    """La oportunidad del cliente pasa a «visita» (la crea si no existe). Idempotente por `dedupe_key`; si falla no deshace la
    visita (ya está en la agenda del asesor): un reintento de la misma llamada la completa."""
    from pack_inmobiliario import oportunidades

    try:
        oportunidad = await oportunidades.registrar_visita(
            context.customer_id,
            inmueble_id=inmueble_id,
            actor="asistente",
            dedupe_key=f"visita:{referencia}",
        )
        async with get_session() as session:
            fila = (
                await session.execute(
                    select(Visita)
                    .where(Visita.tenant_id == _tenant(), Visita.id == visita_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if fila is not None and fila.oportunidad_id is None:
                fila.oportunidad_id = oportunidad.id
    except Exception as exc:
        log.warning("inmobiliario_visita_oportunidad_fallo", error=type(exc).__name__)


async def _crear_fila(
    context: ToolContext,
    inmueble: Inmueble,
    asesor: uuid.UUID | None,
    visita_id: uuid.UUID,
    referencia: str,
    reserva: dict[str, Any],
) -> Visita | None:
    """Inserta la visita y su aviso por el outbox en UNA transacción. Idempotente por `reserva_ref`. `None` si el cliente ya tiene
    otra visita viva a ese inmueble (la carrera que el pre-chequeo no vio): quien llama deshace la reserva."""
    from core.events.outbox import emit_domain

    tenant_id = _tenant()
    inicio, fin = _reserva_inicio(reserva)
    try:
        async with get_session() as session:
            previa = (
                await session.execute(
                    select(Visita).where(
                        Visita.tenant_id == tenant_id,
                        Visita.reserva_ref == referencia,
                        Visita.customer_id == context.customer_id,
                        Visita.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if previa is not None:
                return previa
            visita = Visita(
                id=visita_id,
                inmueble_id=inmueble.id,
                customer_id=context.customer_id,
                asesor_admin_id=asesor,
                reserva_ref=referencia,
                reserva_id=uuid.UUID(str(reserva["reserva_id"]))
                if reserva.get("reserva_id")
                else None,
                inicio=inicio,
                fin=fin,
                estado="agendada",
            )
            session.add(visita)
            await session.flush()
            await emit_domain(
                session,
                tenant_id=tenant_id,
                topic=EVENTO_AGENDADA,
                dedupe_key=f"{EVENTO_AGENDADA}:{visita_id}",
                payload={
                    "visita_id": str(visita_id),
                    "inmueble_id": str(inmueble.id),
                    "customer_id": str(context.customer_id),
                    "asesor_admin_id": str(asesor) if asesor is not None else None,
                    "inicio": inicio.isoformat(),
                },
            )
            return visita
    except IntegrityError as exc:
        if "uq_pack_inmobiliario_visitas_activa" in str(exc.orig):
            return None
        if "uq_pack_inmobiliario_visitas_reserva" in str(exc.orig):
            # Dos llamadas con la misma clave a la vez: la otra ya creó la fila.
            async with get_session() as session:
                return (
                    await session.execute(
                        select(Visita).where(
                            Visita.tenant_id == tenant_id,
                            Visita.reserva_ref == referencia,
                            Visita.customer_id == context.customer_id,
                            Visita.deleted_at.is_(None),
                        )
                    )
                ).scalar_one_or_none()
        raise


def _confirmacion(
    zona: ZoneInfo, plantilla: str, titulo: str, inicio: datetime, **extra: str
) -> str:
    local = inicio.astimezone(zona)
    return (
        # La hora ya termina en punto («1:00 p. m.»): el de la plantilla lo duplicaría.
        re.sub(r"\{hora\}\.(?!\.)", "{hora}", plantilla)
        .replace("{inmueble}", titulo)
        .replace("{fecha}", fecha_texto(local))
        .replace("{hora}", hora_texto(local))
        .replace("{direccion}", extra.get("direccion", ""))
    )


async def agendar(
    arguments: dict[str, Any], context: ToolContext, config: InmobiliarioConfig
) -> dict[str, Any]:
    """Agenda la visita a un inmueble mostrado en un horario ofrecido (idempotente; la confirma el cliente antes, `sensible`)."""
    zona = await zona_del_negocio()
    inmueble, rechazo = await _inmueble_mostrado(arguments, context)
    if inmueble is None:
        return rechazo or {}
    inicio = elegir_horario(
        await ofrecidos(context.conversation_id, inmueble.id), arguments.get("horario")
    )
    if inicio is None:
        return _rechazo(
            "horario_no_ofrecido",
            "Ese horario no está entre los que le ofreciste al cliente para este inmueble. Llama `inmo_disponibilidad_visita` y "
            "usa el número de uno de ellos.",
        )
    existente = await _visita_del_cliente_al_inmueble(
        context.customer_id, inmueble.id, zona
    )
    visita_id = _visita_id(context)
    if existente is not None and existente.id != visita_id:
        return _rechazo(
            "ya_tiene_visita",
            f"El cliente ya tiene una visita a este inmueble el {etiqueta(existente.inicio)}. Si quiere cambiarla, reprográmala.",
        )
    asesor = inmueble.asesor_admin_id
    if asesor is None and await _hay_equipo():
        return _rechazo(
            "sin_asesor",
            "Este inmueble no tiene asesor asignado: no agendes. Un asesor contactará al cliente.",
        )
    referencia = str(visita_id)
    try:
        agenda = await _agenda(context)
        reserva = await agenda.reservar(
            customer_id=context.customer_id,
            admin_id=asesor,
            inicio=inicio,
            duracion=config.duracion_visita_min,
            titulo=f"Visita: {_titulo(inmueble)}"[:120],
            ref_local=referencia,
            idempotency_key=referencia,
        )
    except VisitaError as exc:
        return _rechazo(exc.code, exc.mensaje)
    except SchedulingError as exc:
        return _error_agenda(exc)
    if reserva.get("estado") == "choque":
        return await _choque(context, config, inmueble.id, agenda, asesor, arguments)
    if reserva.get("estado") != "reservada":
        return _rechazo(
            "reserva_no_disponible", "No se pudo reservar el horario; no agendes. Ofrece otro."
        )
    try:
        visita = await _crear_fila(context, inmueble, asesor, visita_id, referencia, dict(reserva))
    except Exception:
        # La cita ya está en la agenda del asesor: sin su fila quedaría huérfana (y con recordatorios). Se deshace y se re-lanza.
        await _deshacer_reserva(agenda, referencia)
        raise
    if visita is None:
        await _deshacer_reserva(agenda, referencia)  # el cliente ya tenía otra visita viva a este inmueble
        return _rechazo("ya_tiene_visita", "El cliente ya tiene una visita agendada a este inmueble.")
    await _registrar_oportunidad(visita.id, inmueble.id, context, referencia)
    datos = await ficha.cargar(inmueble.id)
    revela = await ficha.puede_ver_direccion(config, context.customer_id, inmueble.id) and bool(
        datos and datos.direccion
    )
    if revela:
        await _anotar_direccion(visita.id)
    titulo = _titulo(inmueble)
    plantilla = (
        config.texto_visita_confirmada if revela else config.texto_visita_confirmada_sin_direccion
    )
    resultado: dict[str, Any] = {
        "estado": "agendada",
        RESPALDA_AGENDA: [RESPALDA_AGENDADA, RESPALDA_CITA_EXISTENTE, RESPALDA_DISPONIBILIDAD],
        "visita": str(visita.id),
        "inmueble": titulo,
        "cuando": etiqueta(visita.inicio.astimezone(zona)),
        "direccion_revelada": revela,
        "mensaje": _AVISO_CONFIRMACION,
        "_safe_append": _confirmacion(
            zona,
            plantilla,
            titulo,
            visita.inicio,
            direccion=(datos.direccion or "") if revela and datos else "",
        ),
    }
    if reserva.get("repetida"):
        resultado["repetida"] = True
    return resultado


async def _deshacer_reserva(agenda: Any, referencia: str) -> None:
    """Cancela la cita recién reservada sin que su propio fallo tape el motivo original."""
    try:
        await agenda.cancelar(referencia)
    except Exception as exc:
        log.error("inmobiliario_visita_reserva_huerfana", referencia=referencia, error=type(exc).__name__)


async def _anotar_direccion(visita_id: uuid.UUID) -> None:
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Visita)
                .where(Visita.tenant_id == _tenant(), Visita.id == visita_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if fila is not None and fila.direccion_revelada_at is None:
            fila.direccion_revelada_at = datetime.now(UTC)


# ------------------------------------------------------------------------------------------------ reprogramar y cancelar
async def _cambiar_fila(
    visita_id: uuid.UUID,
    customer_id: uuid.UUID,
    *,
    estado: str,
    inicio: datetime | None,
    fin: datetime | None,
    topic: str,
    dedupe: str,
) -> bool:
    """Actualiza la visita (solo si sigue viva y es de ESE cliente) y escribe su aviso en la misma transacción."""
    from core.events.outbox import emit_domain

    tenant_id = _tenant()
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Visita)
                .where(
                    Visita.tenant_id == tenant_id,
                    Visita.id == visita_id,
                    Visita.customer_id == customer_id,
                    Visita.estado.in_(ESTADOS_VISITA_ACTIVA),
                    Visita.deleted_at.is_(None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if fila is None:
            return False
        fila.estado = estado
        if inicio is not None and fin is not None:
            fila.inicio, fila.fin = inicio, fin
        await emit_domain(
            session,
            tenant_id=tenant_id,
            topic=topic,
            dedupe_key=dedupe,
            payload={
                "visita_id": str(visita_id),
                "inmueble_id": str(fila.inmueble_id),
                "customer_id": str(customer_id),
                "asesor_admin_id": str(fila.asesor_admin_id) if fila.asesor_admin_id else None,
                "inicio": fila.inicio.isoformat(),
            },
        )
    return True


async def reprogramar(
    arguments: dict[str, Any], context: ToolContext, config: InmobiliarioConfig
) -> dict[str, Any]:
    zona = await zona_del_negocio()
    visita, rechazo = await _resolver_visita(arguments.get("visita"), context, config)
    if visita is None:
        return rechazo or {}
    inicio = elegir_horario(
        await ofrecidos(context.conversation_id, visita.id), arguments.get("horario")
    )
    if inicio is None:
        return _rechazo(
            "horario_no_ofrecido",
            "Ese horario no está entre los que le ofreciste al cliente para esta visita. Llama `inmo_disponibilidad_visita` con "
            "`visita` y usa el número de uno de ellos.",
        )
    try:
        agenda = await _agenda(context)
        reserva = await agenda.reagendar(visita.reserva_ref, inicio)
    except VisitaError as exc:
        return _rechazo(exc.code, exc.mensaje)
    except SchedulingError as exc:
        return _error_agenda(exc)
    if reserva.get("estado") == "choque":
        return await _choque(
            context, config, visita.id, agenda, visita.asesor_admin_id, {"visita": arguments.get("visita") or 1}
        )
    nuevo_inicio, nuevo_fin = _reserva_inicio(dict(reserva))
    hecho = await _cambiar_fila(
        visita.id,
        context.customer_id,
        estado="reprogramada",
        inicio=nuevo_inicio,
        fin=nuevo_fin,
        topic=EVENTO_REPROGRAMADA,
        dedupe=f"{EVENTO_REPROGRAMADA}:{visita.id}:{nuevo_inicio.isoformat()}",
    )
    if not hecho:
        return _rechazo("sin_visitas", "Esa visita ya no está vigente.")
    return {
        "estado": "reprogramada",
        RESPALDA_AGENDA: [RESPALDA_REAGENDADA, RESPALDA_CITA_EXISTENTE, RESPALDA_DISPONIBILIDAD],
        "visita": str(visita.id),
        "inmueble": visita.titulo,
        "cuando": etiqueta(nuevo_inicio.astimezone(zona)),
        "mensaje": _AVISO_CONFIRMACION,
        "_safe_append": _confirmacion(
            zona, config.texto_visita_reprogramada, visita.titulo, nuevo_inicio
        ),
    }


async def _ya_cancelada(visita_id: uuid.UUID, customer_id: uuid.UUID) -> bool:
    """El evento de la cancelación llegó antes que la fila: `al_cambiar_cita` ya la cerró, y es lo que el cliente pidió."""
    async with get_session() as session:
        return (
            await session.execute(
                select(Visita.id).where(
                    Visita.tenant_id == _tenant(),
                    Visita.id == visita_id,
                    Visita.customer_id == customer_id,
                    Visita.estado == "cancelada",
                )
            )
        ).first() is not None


async def cancelar(
    arguments: dict[str, Any], context: ToolContext, config: InmobiliarioConfig
) -> dict[str, Any]:
    zona = await zona_del_negocio()
    visita, rechazo = await _resolver_visita(arguments.get("visita"), context, config)
    if visita is None:
        return rechazo or {}
    try:
        agenda = await _agenda(context)
        await agenda.cancelar(visita.reserva_ref)
    except VisitaError as exc:
        return _rechazo(exc.code, exc.mensaje)
    except SchedulingError as exc:
        # La cita ya no existe en la agenda (la canceló el asesor): la visita igual se cierra.
        if exc.code != "reserva_no_encontrada":
            return _error_agenda(exc)
    hecho = await _cambiar_fila(
        visita.id,
        context.customer_id,
        estado="cancelada",
        inicio=None,
        fin=None,
        topic=EVENTO_CANCELADA,
        dedupe=f"{EVENTO_CANCELADA}:{visita.id}",
    )
    if not hecho and not await _ya_cancelada(visita.id, context.customer_id):
        return _rechazo("sin_visitas", "Esa visita ya no está vigente.")
    return {
        "estado": "cancelada",
        RESPALDA_AGENDA: [RESPALDA_CANCELADA],
        "visita": str(visita.id),
        "inmueble": visita.titulo,
        "mensaje": _AVISO_CONFIRMACION,
        "_safe_append": _confirmacion(
            zona, config.texto_visita_cancelada, visita.titulo, visita.inicio
        ),
    }


# ------------------------------------------------------------------------------------------------ cambios hechos en la Agenda
async def al_cambiar_cita(**payload: Any) -> None:
    """`appointment.changed`: si el asesor reprograma o cancela en la Agenda una cita que reservó este pack, la visita lo sigue
    (ADR-0159 §4). Solo actúa sobre citas con la referencia de este pack; los cambios que hizo el propio asistente llegan aquí
    también y no cambian nada (el estado ya coincide). Un fallo no rompe la entrega del evento al resto."""
    try:
        await _aplicar_cambio(payload)
    except Exception as exc:
        log.error("inmobiliario_visita_cambio_fallo", error=type(exc).__name__)


async def _aplicar_cambio(payload: dict[str, Any]) -> None:
    from core.events.outbox import emit_domain

    referencia = str(payload.get("referencia") or "")
    prefijo = f"{SOLICITANTE}:"
    if not referencia.startswith(prefijo):
        return
    ref_local = referencia.removeprefix(prefijo)
    accion = payload.get("accion")
    if accion not in ("reprogramada", "cancelada"):
        return
    tenant_id = _tenant()
    nuevo_inicio: datetime | None = None
    if accion == "reprogramada":
        try:
            nuevo_inicio = datetime.fromisoformat(str(payload.get("inicio")))
        except ValueError:
            return
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Visita)
                .where(
                    Visita.tenant_id == tenant_id,
                    Visita.reserva_ref == ref_local,
                    Visita.estado.in_(ESTADOS_VISITA_ACTIVA),
                    Visita.deleted_at.is_(None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if fila is None:
            return
        if accion == "cancelada":
            fila.estado = "cancelada"
            topic, dedupe = EVENTO_CANCELADA, f"{EVENTO_CANCELADA}:{fila.id}"
        else:
            assert nuevo_inicio is not None
            if fila.inicio == nuevo_inicio:
                return
            duracion = fila.fin - fila.inicio
            fila.inicio, fila.fin, fila.estado = (
                nuevo_inicio,
                nuevo_inicio + duracion,
                "reprogramada",
            )
            topic, dedupe = (
                EVENTO_REPROGRAMADA,
                f"{EVENTO_REPROGRAMADA}:{fila.id}:{nuevo_inicio.isoformat()}",
            )
        await emit_domain(
            session,
            tenant_id=tenant_id,
            topic=topic,
            dedupe_key=dedupe,
            payload={
                "visita_id": str(fila.id),
                "inmueble_id": str(fila.inmueble_id),
                "customer_id": str(fila.customer_id) if fila.customer_id else None,
                "asesor_admin_id": str(fila.asesor_admin_id) if fila.asesor_admin_id else None,
                "inicio": fila.inicio.isoformat(),
                "origen": "agenda",
            },
        )
