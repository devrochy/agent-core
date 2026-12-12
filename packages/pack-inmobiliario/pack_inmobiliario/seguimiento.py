"""Seguimiento después de la visita y encuesta (HU-INMO-21, ADR-0156, design.md «Crons» y «Eventos»).

La asistencia la marca el equipo en la Agenda (pack-calendar, HU-SH-02): el pack no tiene una pantalla paralela.

- `appointment.attended` → la visita pasa a `realizada` y queda `resultado_at`. `appointment.no_show` → pasa a `no_asistio`.
  Los dos se cruzan por `visitas.reserva_id` (la cita) y solo tocan filas de este negocio y de este pack. Ambos emiten el evento
  de dominio plano `inmobiliario.visita_realizada` / `inmobiliario.visita_no_asistida` (no son avisos al cliente).
- **No asistió.** El aviso que ofrece reagendar es el del core (`appointment.no_show`, ADR-0108). Aquí solo se anota
  `reprogramacion_ofrecida_at`, y solo la primera vez que el cliente falta a ese inmueble: es lo que habilita reprogramar con
  `perdida` en las herramientas de visitas (ver `visitas.inmueble_perdido`). La segunda falta no vuelve a abrirlo.
- **Encuesta.** El cron `seguimiento_post_visita` (cada 30 min) toma las visitas realizadas hace `horas_encuesta_post_visita` o
  más que aún no tienen encuesta y emite el aviso declarado `inmobiliario.visita_encuesta` por el outbox, en la MISMA
  transacción que `encuesta_enviada_at` (o salen las dos o ninguna). El aviso lo manda el handler genérico de avisos de pack
  (ventana, plantilla mapeada, idempotencia).
- **Respuesta.** `registrar_encuesta` (la tool `inmo_registrar_encuesta`): la visita sale del `customer_id` del `ToolContext`
  (la realizada más reciente con encuesta enviada y sin responder), nunca de un argumento. Guarda la calificación y el interés;
  si le interesa deja una nota en la oportunidad y le avisa al asesor (push).

Todo lo que viene de fuera es dato (invariante 7): el negocio sale de `tenant_scope`, jamás del payload.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from core.db.session import get_session
from core.mcp.types import ToolContext
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id, tenant_scope
from pack_inmobiliario.config import InmobiliarioConfig, config_del_negocio
from pack_inmobiliario.models import ESTADOS_VISITA_ACTIVA, Inmueble, Visita

log = get_logger(__name__)

EVENTO_REALIZADA = "inmobiliario.visita_realizada"
EVENTO_NO_ASISTIDA = "inmobiliario.visita_no_asistida"
EVENTO_ENCUESTA = "inmobiliario.visita_encuesta"
LOTE = 200
# Hasta cuándo una encuesta enviada se puede responder: pasado este plazo la respuesta del cliente ya no es de esa visita.
DIAS_PARA_RESPONDER = 14
INTERESES = ("me_interesa", "no_me_interesa")
TITULO_INTERES = "A tu cliente le interesa el inmueble"
CUERPO_INTERES = "Respondió la encuesta de la visita al inmueble {codigo}: le interesa. Escríbele para seguir."


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


def _ahora() -> datetime:
    return datetime.now(UTC)


def _uuid(valor: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(valor))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------------------------- asistencia (Agenda)
async def _marcar(payload: dict[str, Any], *, asistio: bool) -> None:
    from core.events.outbox import emit_domain

    cita = _uuid(payload.get("appointment_id"))
    if cita is None:
        return
    tenant_id = _tenant()
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Visita)
                .where(Visita.tenant_id == tenant_id, Visita.reserva_id == cita, Visita.deleted_at.is_(None))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if fila is None:
            return
        estado = "realizada" if asistio else "no_asistio"
        if fila.estado == estado:
            return
        # Se puede corregir una marca equivocada de la Agenda, pero no tras mandar la encuesta (ya salió).
        permitidos = (*ESTADOS_VISITA_ACTIVA, "no_asistio") if asistio else (*ESTADOS_VISITA_ACTIVA, "realizada")
        if fila.estado not in permitidos or (not asistio and fila.encuesta_enviada_at is not None):
            return
        fila.estado = estado
        fila.resultado_at = _ahora()
        if not asistio and fila.customer_id is not None and fila.reprogramacion_ofrecida_at is None:
            previa = (
                await session.execute(
                    select(Visita.id)
                    .where(
                        Visita.tenant_id == tenant_id,
                        Visita.customer_id == fila.customer_id,
                        Visita.inmueble_id == fila.inmueble_id,
                        Visita.id != fila.id,
                        Visita.reprogramacion_ofrecida_at.is_not(None),
                        Visita.deleted_at.is_(None),
                    )
                    .limit(1)
                )
            ).first()
            if previa is None:  # una sola vez por cliente e inmueble
                fila.reprogramacion_ofrecida_at = fila.resultado_at
        topic = EVENTO_REALIZADA if asistio else EVENTO_NO_ASISTIDA
        await emit_domain(
            session,
            tenant_id=tenant_id,
            topic=topic,
            dedupe_key=f"{topic}:{fila.id}",
            payload={
                "visita_id": str(fila.id),
                "inmueble_id": str(fila.inmueble_id),
                "customer_id": str(fila.customer_id) if fila.customer_id else None,
                "asesor_admin_id": str(fila.asesor_admin_id) if fila.asesor_admin_id else None,
            },
        )


async def al_asistir(**payload: Any) -> None:
    """`appointment.attended`: la visita de esa cita se realizó. Un fallo no rompe la entrega al resto de los consumidores."""
    try:
        await _marcar(payload, asistio=True)
    except Exception as exc:
        log.error("inmobiliario_visita_asistio_fallo", error=type(exc).__name__)


async def al_no_asistir(**payload: Any) -> None:
    """`appointment.no_show`: el cliente no llegó a la visita."""
    try:
        await _marcar(payload, asistio=False)
    except Exception as exc:
        log.error("inmobiliario_visita_no_asistio_fallo", error=type(exc).__name__)


# ---------------------------------------------------------------------------------------------- cron: encuesta
async def _emitir_encuesta(visita_id: uuid.UUID, limite: datetime) -> bool:
    """Emite el aviso de UNA visita y la marca, en una transacción. `False` si ya no le toca (otro proceso, o la corrigieron)."""
    from core.events.outbox import emit_domain
    from pack_inmobiliario.visitas import _titulo

    tenant_id = _tenant()
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Visita, Inmueble)
                .join(Inmueble, (Inmueble.tenant_id == Visita.tenant_id) & (Inmueble.id == Visita.inmueble_id))
                .where(
                    Visita.tenant_id == tenant_id,
                    Visita.id == visita_id,
                    Visita.estado == "realizada",
                    Visita.encuesta_enviada_at.is_(None),
                    Visita.resultado_at <= limite,
                    Visita.customer_id.is_not(None),
                    Visita.deleted_at.is_(None),
                )
                .with_for_update(of=Visita)
            )
        ).first()
        if fila is None:
            return False
        visita, inmueble = fila
        await emit_domain(
            session,
            tenant_id=tenant_id,
            topic=EVENTO_ENCUESTA,
            dedupe_key=f"{EVENTO_ENCUESTA}:{visita.id}",
            payload={
                "customer_id": str(visita.customer_id),
                "visita_id": str(visita.id),
                "inmueble": {"titulo": _titulo(inmueble)},
            },
        )
        visita.encuesta_enviada_at = _ahora()
        return True


async def enviar_encuestas(ahora: datetime | None = None) -> int:
    """Negocio actual: las encuestas que ya cumplieron su espera. Devuelve cuántas emitió."""
    tenant_id = _tenant()
    config = await config_del_negocio()
    limite = (ahora or _ahora()) - timedelta(hours=config.horas_encuesta_post_visita)
    async with get_session() as session:
        ids = list(
            (
                await session.execute(
                    select(Visita.id)
                    .where(
                        Visita.tenant_id == tenant_id,
                        Visita.estado == "realizada",
                        Visita.encuesta_enviada_at.is_(None),
                        Visita.resultado_at <= limite,
                        Visita.customer_id.is_not(None),
                        Visita.deleted_at.is_(None),
                    )
                    .order_by(Visita.resultado_at)
                    .limit(LOTE)
                )
            ).scalars()
        )
    enviadas = 0
    for visita_id in ids:
        try:
            if await _emitir_encuesta(visita_id, limite):
                enviadas += 1
        except Exception as exc:
            log.error("inmobiliario_encuesta_fallo", visita_id=str(visita_id), error=type(exc).__name__)
    return enviadas


async def enviar_encuestas_todos() -> int:
    """El cron: recorre los negocios con el pack. Uno que falla no corta a los demás."""
    from pack_inmobiliario.cercanias import _negocios_activos
    from pack_inmobiliario.relevo import _pack_habilitado

    total = 0
    for tenant_id in await _negocios_activos():
        try:
            async with tenant_scope(tenant_id):
                if not await _pack_habilitado(tenant_id):
                    continue
                total += await enviar_encuestas()
        except Exception as exc:
            log.error("inmobiliario_encuestas_fallo", tenant_id=str(tenant_id), error=type(exc).__name__)
    return total


# ---------------------------------------------------------------------------------------------- tool: respuesta
def _calificacion(valor: object) -> int | None:
    if isinstance(valor, bool) or valor is None:
        return None
    try:
        n = int(valor)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None
    return n if 1 <= n <= 5 else None


def _interes(valor: object) -> str | None:
    if isinstance(valor, bool):
        return "me_interesa" if valor else "no_me_interesa"
    return None


def _rechazo(codigo: str, mensaje: str) -> dict[str, Any]:
    return {"estado": "rechazada", "error": codigo, "mensaje": mensaje}


async def registrar_encuesta(
    arguments: dict[str, Any], context: ToolContext, config: InmobiliarioConfig
) -> dict[str, Any]:
    """Guarda lo que el cliente contestó de la encuesta de su última visita. La visita sale del cliente, no de un argumento."""
    from pack_inmobiliario.visitas import _titulo

    calificacion = _calificacion(arguments.get("calificacion"))
    interes = _interes(arguments.get("interesa"))
    if calificacion is None and interes is None:
        return _rechazo(
            "sin_respuesta",
            "Falta lo que contestó el cliente: la calificación (un entero de 1 a 5) y/o si le interesa (sí o no). No inventes ninguna.",
        )
    tenant_id = _tenant()
    desde = _ahora() - timedelta(days=DIAS_PARA_RESPONDER)
    nuevo_interes = False
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Visita, Inmueble)
                .join(Inmueble, (Inmueble.tenant_id == Visita.tenant_id) & (Inmueble.id == Visita.inmueble_id))
                .where(
                    Visita.tenant_id == tenant_id,
                    Visita.customer_id == context.customer_id,
                    Visita.estado == "realizada",
                    Visita.encuesta_enviada_at.is_not(None),
                    Visita.encuesta_enviada_at >= desde,
                    Visita.deleted_at.is_(None),
                )
                .order_by(Visita.encuesta_enviada_at.desc())
                .limit(1)
                .with_for_update(of=Visita)
            )
        ).first()
        if fila is None:
            return _rechazo(
                "sin_encuesta",
                "El cliente no tiene una encuesta de visita pendiente. No registres nada; responde con normalidad a lo que dijo.",
            )
        visita, inmueble = fila
        # La primera respuesta de cada dato es la que vale: repetirla (o un reintento) no la cambia.
        if calificacion is not None and visita.calificacion is None:
            visita.calificacion = calificacion
        if interes is not None and visita.interes_post is None:
            visita.interes_post = interes
            nuevo_interes = True
        visita_id, titulo, codigo = visita.id, _titulo(inmueble), inmueble.codigo
        asesor_visita = visita.asesor_admin_id
        interes_final = visita.interes_post
    if nuevo_interes:
        await _avisar_interes(context, visita_id, interes_final == "me_interesa", codigo, asesor_visita)
    plantilla = config.texto_encuesta_gracias_interes if interes_final == "me_interesa" else config.texto_encuesta_gracias
    return {
        "estado": "registrada",
        "visita": str(visita_id),
        "inmueble": titulo,
        "mensaje": "Registrada. El servidor agrega el cierre al final de tu respuesta: no lo repitas ni prometas nada más.",
        "_safe_append": plantilla.replace("{inmueble}", titulo),
    }


async def _avisar_interes(
    context: ToolContext, visita_id: uuid.UUID, interesa: bool, codigo: str, asesor_visita: uuid.UUID | None
) -> None:
    """Nota en la oportunidad y push al asesor. Un fallo aquí no deshace la respuesta ya guardada (un reintento no duplica la nota)."""
    from pack_inmobiliario import oportunidades

    try:
        asesor = await oportunidades.registrar_interes(context.customer_id, visita_id=visita_id, interesa=interesa)
        asesor = asesor or asesor_visita
        if interesa and asesor is not None:
            from core.tasks.push_tasks import send_push_batch

            send_push_batch.delay(
                str(_tenant()),
                [str(asesor)],
                TITULO_INTERES,
                CUERPO_INTERES.format(codigo=codigo),
                {"type": "pack_inmobiliario.visita_interes", "visitaId": str(visita_id)},
            )
    except Exception as exc:
        log.warning("inmobiliario_encuesta_interes_fallo", visita_id=str(visita_id), error=type(exc).__name__)
