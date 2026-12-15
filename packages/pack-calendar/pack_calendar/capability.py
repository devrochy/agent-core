"""Implementación de `SchedulingCapability` sobre la agenda interna (HU-INMO-06, ADR-0159).

Sin estado en la instancia: cada operación lee la configuración y las agendas del negocio actual
(`tenant_scope`) y no guarda cachés ni tokens. Una reserva es UNA transacción: cita, historial y
avisos (`appointment.changed` y `appointment.confirmed`, por el outbox) se escriben juntos, así que
el pack dueño de la cita se entera siempre de lo que pasa con ella.

Alcance: agendas internas. Reservar en Google necesita el HTTP acotado de una tool (`ToolContext`)
y la exclusión de solape no lo cubre: responde `agenda_no_interna`.
La capacidad reserva sin tipo de cita (con `duracion` explícita) y no escribe al cliente: la
confirmación es del pack que llama (solo manda el correo de la cita si ese pack dio el correo).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from core.scheduling import Alternativas, Reserva, SchedulingError
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_calendar import agendas
from pack_calendar.agendas import Agenda
from pack_calendar.config import CalendarConfig

log = get_logger(__name__)

_MAX_DIAS = 31
_DIAS_ALTERNATIVAS = 7
_INDICE_IDEMPOTENCIA = "uq_pack_calendar_appts_idempotency"
_NO_HAY_RESERVA = "No hay una reserva vigente con esa referencia."


def _solicitante(referencia: str) -> str:
    return referencia.split(":", 1)[0]


def _repetida(previa: Any, customer_id: uuid.UUID, referencia: str) -> Reserva:
    """La clave ya tiene reserva: se devuelve tal cual está, si es del mismo cliente y referencia."""
    if previa.customer_id != customer_id or previa.referencia != referencia:
        raise SchedulingError("Esa clave de idempotencia ya se usó con otros datos.", code="datos_invalidos")
    return _reserva(previa, "reservada" if previa.status == "scheduled" else "cancelada", repetida=True)


def _reserva(cita: Any, estado: str, *, repetida: bool = False) -> Reserva:
    out: Reserva = {
        "estado": estado,  # type: ignore[typeddict-item]
        "reserva_id": str(cita.id),
        "inicio": cita.start_at.isoformat(),
        "fin": cita.end_at.isoformat(),
    }
    if repetida:
        out["repetida"] = True
    return out


class PackCalendarScheduling:
    """`SchedulingCapability` de pack-calendar."""

    # ------------------------------------------------------------ resolución
    async def _contexto(self, admin_id: uuid.UUID | None) -> tuple[Any, Agenda, CalendarConfig]:
        from pack_calendar.skills import CalendarSkill

        skill = CalendarSkill()
        base = await skill._tenant_config()
        usables = agendas.disponibles(await agendas.listar(base, solo_activas=True), base)
        if admin_id is None:
            agenda = next((a for a in usables if a.is_default), None)
        else:
            propias = [a for a in usables if a.responsable_admin_id == admin_id]
            if len(propias) > 1:
                raise SchedulingError("El asesor tiene más de una agenda activa.", code="agenda_ambigua")
            agenda = propias[0] if propias else None
        if agenda is None:
            raise SchedulingError("El asesor no tiene una agenda.", code="sin_agenda_del_asesor")
        return skill, agenda, self._cfg(agenda, base)

    @staticmethod
    def _cfg(agenda: Agenda, base: CalendarConfig) -> CalendarConfig:
        cfg = agendas.config_de(agenda, base)
        if cfg.source == "google":
            raise SchedulingError("La agenda es de Google.", code="agenda_no_interna")
        return cfg

    # ----------------------------------------------------------- disponibilidad
    @staticmethod
    async def _libres_del_dia(
        skill: Any, cfg: CalendarConfig, agenda: Agenda, dia: date, duracion: int, limite: int
    ) -> list[str]:
        from pack_calendar.skills import _free_slots, _open_window

        tz = ZoneInfo(cfg.timezone)
        ahora = datetime.now(tz)
        if dia < ahora.date():
            return []
        dia_s = dia.isoformat()
        _busy, intervalos = await skill._local_busy(dia_s, tz, agenda=agenda)
        return _free_slots(
            _open_window(cfg, dia_s),
            intervalos,
            tz,
            dia_s,
            slot_minutes=cfg.slot_minutes,
            duration_minutes=duracion,
            buffer_minutes=cfg.buffer_minutes,
            limit=limite,
            not_before=ahora if dia == ahora.date() else None,
        )

    async def disponibilidad(
        self, admin_id: uuid.UUID | None, desde: datetime, hasta: datetime, duracion: int
    ) -> list[datetime]:
        skill, agenda, cfg = await self._contexto(admin_id)
        tz = ZoneInfo(cfg.timezone)
        dia = desde.astimezone(tz).date()
        ultimo = min(hasta.astimezone(tz).date(), dia + timedelta(days=_MAX_DIAS - 1))
        salida: list[datetime] = []
        while dia <= ultimo:
            for hhmm in await self._libres_del_dia(skill, cfg, agenda, dia, duracion, 500):
                h, m = hhmm.split(":")
                inicio = datetime(dia.year, dia.month, dia.day, int(h), int(m), tzinfo=tz)
                if desde <= inicio <= hasta:
                    salida.append(inicio)
            dia += timedelta(days=1)
        return salida

    async def _choque(
        self, skill: Any, cfg: CalendarConfig, agenda: Agenda, inicio: datetime, duracion: int, motivo: str
    ) -> Reserva:
        """Choque de horario: resultado de negocio con horarios alternativos, no una excepción."""
        dia = inicio.astimezone(ZoneInfo(cfg.timezone)).date()
        libres = await self._libres_del_dia(skill, cfg, agenda, dia, duracion, 12)
        proximos: list[dict[str, Any]] = []
        if not libres:
            for i in range(1, _DIAS_ALTERNATIVAS + 1):
                siguiente = dia + timedelta(days=i)
                horarios = await self._libres_del_dia(skill, cfg, agenda, siguiente, duracion, 6)
                if horarios:
                    proximos.append({"fecha": siguiente.isoformat(), "horarios_libres": horarios})
                if len(proximos) >= 3:
                    break
        alternativas: Alternativas = {
            "fecha": dia.isoformat(),
            "horarios_libres": libres,
            "proximos_dias": proximos,
        }
        return {"estado": "choque", "motivo": motivo, "alternativas": alternativas}

    # ------------------------------------------------------------- lecturas
    @staticmethod
    async def _una_cita(*condiciones: Any) -> Any | None:
        from core.db.session import get_session
        from pack_calendar.models import Appointment

        async with get_session() as session:
            return (
                await session.execute(
                    select(Appointment)
                    .where(
                        Appointment.tenant_id == get_current_tenant_id(),
                        Appointment.deleted_at.is_(None),
                        *condiciones,
                    )
                    .order_by(Appointment.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()

    async def _por_clave(self, clave: str) -> Any | None:
        from pack_calendar.models import Appointment

        return await self._una_cita(Appointment.idempotency_key == clave)

    async def _por_referencia(self, referencia: str, estado: str) -> Any | None:
        from pack_calendar.models import Appointment

        return await self._una_cita(Appointment.referencia == referencia, Appointment.status == estado)

    @staticmethod
    async def _validar_cliente(customer_id: uuid.UUID) -> None:
        from core.db.models import Customer
        from core.db.session import get_session

        async with get_session() as session:
            cliente = await session.get(Customer, customer_id)
        if cliente is None or cliente.tenant_id != get_current_tenant_id():
            raise SchedulingError("El cliente no es de este negocio.", code="cliente_invalido")

    # ------------------------------------------------------------ escrituras
    @staticmethod
    async def _historial(
        session: Any, cita: Any, accion: str, *, antes: datetime | None, despues: datetime | None
    ) -> None:
        """Historial + aviso al equipo (`appointment.changed`) en la sesión de la escritura."""
        from pack_calendar.demo import emitir_cambio
        from pack_calendar.models import AppointmentEvent

        evento = AppointmentEvent(
            tenant_id=cita.tenant_id,
            appointment_id=cita.id,
            action=accion,
            title=cita.title or "",
            old_start_at=antes,
            new_start_at=despues,
            actor=_solicitante(cita.referencia or "") or "capacidad",
        )
        session.add(evento)
        await session.flush()
        await emitir_cambio(
            session,
            appointment_id=cita.id,
            accion=accion,
            titulo=cita.title or "",
            inicio=despues or antes,
            evento_id=evento.id,
        )

    async def reservar(
        self,
        *,
        customer_id: uuid.UUID,
        admin_id: uuid.UUID | None,
        inicio: datetime,
        duracion: int,
        titulo: str,
        referencia: str,
        idempotency_key: str,
        correo: str | None = None,
    ) -> Reserva:
        from core.db.session import get_session
        from core.events.outbox import emit_domain
        from core.gateway.channels.email import single_recipient
        from core.shared.events import ON_APPOINTMENT_CONFIRMED
        from pack_calendar.demo import es_bloqueo_mutuo, es_solape
        from pack_calendar.models import Appointment

        tenant_id = get_current_tenant_id()
        if tenant_id is None:
            raise SchedulingError("Sin negocio activo.", code="sin_negocio")
        await self._validar_cliente(customer_id)
        previa = await self._por_clave(idempotency_key)
        if previa is not None:
            return _repetida(previa, customer_id, referencia)
        correo = (correo or "").strip() or None
        if correo is not None and single_recipient(correo) is None:
            raise SchedulingError("El correo no es válido.", code="datos_invalidos")
        skill, agenda, cfg = await self._contexto(admin_id)
        fin = inicio + timedelta(minutes=duracion)
        conflicto = await skill._validate_internal_slot(cfg, inicio, fin, agenda=agenda)
        if conflicto is not None:
            return await self._choque(skill, cfg, agenda, inicio, duracion, conflicto)

        cita: Any = None
        for intento in range(3):
            try:
                async with get_session() as session:
                    cita = Appointment(
                        tenant_id=tenant_id,
                        customer_id=customer_id,
                        title=titulo or "Cita",
                        attendee_email=correo,
                        start_at=inicio,
                        end_at=fin,
                        status="scheduled",
                        created_by="assistant",
                        timezone=cfg.timezone,
                        asignado_admin_id=agenda.responsable_admin_id or admin_id,
                        calendar_id=agenda.id,
                        referencia=referencia,
                        idempotency_key=idempotency_key,
                    )
                    session.add(cita)
                    await session.flush()
                    await self._historial(session, cita, "programada", antes=None, despues=inicio)
                    await emit_domain(
                        session,
                        tenant_id=tenant_id,
                        topic=ON_APPOINTMENT_CONFIRMED,
                        dedupe_key=f"{ON_APPOINTMENT_CONFIRMED}:{cita.id}",
                        payload={
                            "appointment_id": str(cita.id),
                            "customer_id": str(customer_id),
                            "origen": "asistente",
                            "referencia_cita": referencia,
                        },
                    )
                break
            except Exception as exc:
                if isinstance(exc, IntegrityError) and _INDICE_IDEMPOTENCIA in str(getattr(exc, "orig", exc)):
                    # Otra llamada con la misma clave ganó la carrera: la cita que quedó es esa.
                    ganadora = await self._por_clave(idempotency_key)
                    if ganadora is not None:
                        return _repetida(ganadora, customer_id, referencia)
                if es_solape(exc):
                    return await self._choque(skill, cfg, agenda, inicio, duracion, "occupied")
                if es_bloqueo_mutuo(exc) and intento < 2:
                    continue
                raise
        if correo is not None:
            await self._correo(skill, cfg, cita.title, inicio, fin, correo)
        return _reserva(cita, "reservada")

    @staticmethod
    async def _correo(
        skill: Any, cfg: CalendarConfig, titulo: str, inicio: datetime, fin: datetime, correo: str
    ) -> None:
        """Correo determinista de la cita (solo si el pack que llama dio el correo). Best-effort."""
        from pack_calendar.skills import _calendar_link

        try:
            enlace = _calendar_link(
                inicio, fin, titulo, f"Cita agendada con {await skill._business_name()}", cfg.timezone
            )
            await skill._notify_appointment_email(
                "confirmed", title=titulo, start=inicio, attendee_email=correo, config=cfg, link=enlace
            )
        except Exception as exc:
            log.warning("calendar_capability_correo_failed", error=type(exc).__name__)

    async def reagendar(self, referencia: str, inicio: datetime) -> Reserva:
        from core.db.models import utcnow
        from core.db.session import get_owned, get_session
        from pack_calendar.demo import es_solape
        from pack_calendar.models import Appointment
        from pack_calendar.skills import CalendarSkill

        cita = await self._por_referencia(referencia, "scheduled")
        if cita is None:
            raise SchedulingError(_NO_HAY_RESERVA, code="reserva_no_encontrada")
        skill = CalendarSkill()
        base = await skill._tenant_config()
        agenda = agendas.por_id(cita.calendar_id, await agendas.listar(base))
        if agenda is None:
            raise SchedulingError("La agenda de la reserva ya no existe.", code="sin_agenda_del_asesor")
        cfg = self._cfg(agenda, base)
        duracion = max(1, int((cita.end_at - cita.start_at).total_seconds() // 60))
        fin = inicio + timedelta(minutes=duracion)
        conflicto = await skill._validate_internal_slot(cfg, inicio, fin, exclude_appt_id=cita.id, agenda=agenda)
        if conflicto is not None:
            return await self._choque(skill, cfg, agenda, inicio, duracion, conflicto)
        try:
            async with get_session() as session:
                fila = await get_owned(session, Appointment, cita.id, get_current_tenant_id())
                if fila is None or fila.status != "scheduled":
                    raise SchedulingError(_NO_HAY_RESERVA, code="reserva_no_encontrada")
                antes = fila.start_at
                fila.start_at, fila.end_at, fila.updated_at = inicio, fin, utcnow()
                await session.flush()
                await self._historial(session, fila, "reprogramada", antes=antes, despues=inicio)
        except Exception as exc:
            if es_solape(exc):
                return await self._choque(skill, cfg, agenda, inicio, duracion, "occupied")
            raise
        cita.start_at, cita.end_at = inicio, fin
        return _reserva(cita, "reagendada")

    async def cancelar(self, referencia: str) -> Reserva:
        from core.db.models import utcnow
        from core.db.session import get_owned, get_session
        from pack_calendar.models import Appointment

        cita = await self._por_referencia(referencia, "scheduled")
        if cita is None:
            previa = await self._por_referencia(referencia, "cancelled")
            if previa is not None:
                return _reserva(previa, "cancelada", repetida=True)
            raise SchedulingError(_NO_HAY_RESERVA, code="reserva_no_encontrada")
        async with get_session() as session:
            fila = await get_owned(session, Appointment, cita.id, get_current_tenant_id())
            if fila is None or fila.status != "scheduled":
                raise SchedulingError(_NO_HAY_RESERVA, code="reserva_no_encontrada")
            fila.status, fila.updated_at = "cancelled", utcnow()
            await session.flush()
            await self._historial(session, fila, "cancelada", antes=fila.start_at, despues=None)
        return _reserva(cita, "cancelada")
