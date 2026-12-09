"""Cron jobs de pack-calendar (HU-SH-02).

- `recordatorios_de_citas` (cada 15 min): recuerda la cita al cliente `recordatorios_horas`
  antes (por defecto 24 h y 1 h), una sola vez cada uno (`dedupe_key`), por el outbox: el
  core la envía como plantilla o como texto según la ventana de 24 h (ADR-0108).

  Solo con recordatorios en el plan (`features.campanas`, desde Basic, HU-BILL-26). En un plan
  sin ellos (Free) el recordatorio no sale pero su evento se emite igual, marcado `frenado`: el
  core lo deja como mensaje `failed` con el motivo bajo el id estable del aviso y la `dedupe_key`
  queda consumida, así que al subir de plan no se reenvía (mismo criterio que la pausa, D-76).

- `citas_sin_marcar` (cada hora, #412): una cita solo sale de `scheduled` cuando alguien marca su asistencia a mano. Pasadas
  `AVISO_HORAS` desde su fin sin marcar, avisa al responsable (o al equipo) por el centro de notificaciones, una vez por
  cita (`dedupe_key`). Pasados `CIERRE_DIAS` la cierra en `sin_marcar`, un estado neutro: no es `no_asistio`, que ofrece
  reagendar al cliente. Así `scheduled` vuelve a significar «pendiente». Es trabajo interno: no escribe a clientes.

El decorador `@register_cron` salta si el pack está inactivo; el filtro por negocio
habilitado es explícito (`_tenant_ids`, ADR-0019).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text

from core.billing.campanas_del_plan import MOTIVO as MOTIVO_PLAN
from core.billing.campanas_del_plan import RECORDATORIOS, plan_que_frena
from core.db.session import get_owned, get_session
from core.events.outbox import emit_domain
from core.shared.events import ON_APPOINTMENT_REMINDER
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from core.tasks.cron_negocio import debe_correr, registrar, registrar_fallo
from core.tasks.decorators import register_cron
from pack_calendar.models import Appointment, AppointmentType

log = get_logger(__name__)

PACK_ID = "pack_calendar"

CRON_RECORDATORIOS = f"{PACK_ID}.recordatorios_de_citas"
CRON_SIN_MARCAR = f"{PACK_ID}.citas_sin_marcar"

# Decisión del dueño (2026-12-08, #412): aviso unas horas después de la cita y cierre a los 3 días.
AVISO_HORAS = 6
CIERRE_DIAS = 3
# Tope de avisos por negocio y pasada: lo que haya de más sale en la siguiente (cada hora).
LOTE_DE_AVISOS = 50


async def _tenant_ids() -> list[uuid.UUID]:
    """Negocios con este pack entre los packs del negocio (`packs_del_negocio`, ADR-0206 §5)."""
    from core.agents.instalaciones_agente import packs_del_negocio

    async with get_session() as session:
        rows = (await session.execute(text("select id from tenants where deleted_at is null"))).scalars().all()
    result: list[uuid.UUID] = []
    for raw in rows:
        tid = uuid.UUID(str(raw))
        try:
            async with tenant_scope(tid):
                if PACK_ID in await packs_del_negocio(tid):
                    result.append(tid)
        except Exception:
            continue
    return result


async def _config():  # type: ignore[no-untyped-def]
    from core.plugin_manager import plugin_manager
    from pack_calendar.config import CalendarConfig

    try:
        config = await plugin_manager.load_config(PACK_ID)
    except Exception:
        config = None
    return config if isinstance(config, CalendarConfig) else CalendarConfig()


def recordatorio_que_toca(inicio: datetime, creada: datetime, ahora: datetime, horas: list[int]) -> int | None:
    """Recordatorio (en horas) que corresponde enviar ahora, o None.

    Se envía entre `inicio − h` y la mitad de ese plazo (mín. 15 min), y solo si la cita
    ya existía en `inicio − h` (una cita agendada para dentro de 2 h no recibe el de 24 h).
    """
    for h in sorted({int(x) for x in horas if int(x) > 0}, reverse=True):
        momento = inicio - timedelta(hours=h)
        ventana = max(timedelta(hours=h) / 2, timedelta(minutes=15))
        if momento <= ahora < min(momento + ventana, inicio) and creada <= momento:
            return h
    return None


@register_cron(PACK_ID, "*/15 * * * *")
async def recordatorios_de_citas() -> None:
    await _recordatorios_de_citas(datetime.now(UTC))


async def _recordatorios_de_citas(now: datetime) -> int:
    from pack_calendar.demo import datos_de_cita, enlace_de

    enviados = 0
    for tenant_id in await _tenant_ids():
        async with tenant_scope(tenant_id):
            if not await debe_correr(tenant_id, CRON_RECORDATORIOS, ahora=now):
                continue
            enviados_negocio = 0
            frenados_negocio = 0
            config = await _config()
            horas = [int(h) for h in (config.recordatorios_horas or []) if int(h) > 0]
            if not horas:
                continue
            # Recordatorios desde Basic (HU-BILL-26). Sin suscripción o con un plan desconocido, None: sale.
            plan_frena = await plan_que_frena(tenant_id, RECORDATORIOS)
            async with get_session() as session:
                citas = (
                    await session.execute(
                        select(Appointment).where(
                            Appointment.tenant_id == tenant_id,
                            Appointment.status == "scheduled",
                            Appointment.deleted_at.is_(None),
                            Appointment.customer_id.isnot(None),
                            Appointment.start_at > now,
                            Appointment.start_at <= now + timedelta(hours=max(horas)),
                        )
                    )
                ).scalars().all()
                for cita in citas:
                    h = recordatorio_que_toca(cita.start_at, cita.created_at, now, horas)
                    if h is None:
                        continue
                    tipo = (
                        await get_owned(session, AppointmentType, cita.appointment_type_id, tenant_id)
                        if cita.appointment_type_id
                        else None
                    )
                    datos = datos_de_cita(cita.title, cita.start_at, cita.timezone or config.timezone, enlace_de(tipo, config))
                    insertado = await emit_domain(
                        session,
                        tenant_id=tenant_id,
                        topic=ON_APPOINTMENT_REMINDER,
                        dedupe_key=f"appt_reminder:{cita.id}:{h}",
                        payload={
                            "appointment_id": str(cita.id),
                            "customer_id": str(cita.customer_id),
                            "horas": h,
                            **datos,
                            "texto": config.recordatorio_texto,
                            # El core no lo envía y lo deja `failed` con este motivo (HU-BILL-26).
                            **({"frenado": MOTIVO_PLAN} if plan_frena else {}),
                        },
                    )
                    if plan_frena:
                        frenados_negocio += int(insertado)
                    else:
                        enviados += int(insertado)
                        enviados_negocio += int(insertado)
            if frenados_negocio:
                log.info(
                    "citas_recordatorios_frenados", tenant_id=str(tenant_id), motivo=MOTIVO_PLAN,
                    plan=plan_frena, frenados=frenados_negocio,
                )
                await registrar(
                    tenant_id, CRON_RECORDATORIOS, acciones=0, status="skipped",
                    resumen=f"{frenados_negocio} recordatorios no enviados: tu plan no incluye recordatorios",
                )
                continue
            await registrar(
                tenant_id, CRON_RECORDATORIOS, acciones=enviados_negocio,
                resumen=f"{enviados_negocio} recordatorios enviados",
            )
    if enviados:
        log.info("citas_recordatorios", enviados=enviados)
    return enviados


@register_cron(PACK_ID, "0 * * * *")
async def citas_sin_marcar() -> None:
    await _citas_sin_marcar(datetime.now(UTC))


def _aviso_de_cita(cita: Appointment, zona: str):  # type: ignore[no-untyped-def]
    from zoneinfo import ZoneInfo

    from core.notifications.spec import NotificationSpec

    local = cita.start_at.astimezone(ZoneInfo(zona))
    return NotificationSpec(
        event_key="calendar.cita_sin_marcar",
        category="agenda",
        severity="info",
        title="Marca la asistencia de una cita",
        body=f"La cita «{cita.title}» del {local:%d/%m} a las {local:%H:%M} ya pasó y no se marcó si el cliente asistió.",
        # Una vez por cita: el aviso no se repite en cada pasada.
        dedupe_key=f"cita_sin_marcar:{cita.id}",
        section="pack_calendar:notificaciones",
        audience_admin_id=cita.asignado_admin_id,
        data={"kind": "cita_sin_marcar", "appointment_id": str(cita.id)},
        target={"entity": "cita", "id": str(cita.id), "section": "pack_calendar"},
    )


async def _citas_sin_marcar(now: datetime) -> dict[str, int]:
    """Avisa y cierra las citas pasadas que siguen en `scheduled`. Devuelve `{avisos, cerradas}`."""
    from core.notifications.service import notify

    avisos = cerradas = 0
    for tenant_id in await _tenant_ids():
        try:
            async with tenant_scope(tenant_id):
                if not await debe_correr(tenant_id, CRON_SIN_MARCAR, ahora=now):
                    continue
                config = await _config()
                avisos_negocio = cerradas_negocio = 0
                async with get_session() as session:
                    pendientes = (
                        await session.execute(
                            select(Appointment)
                            .where(
                                Appointment.tenant_id == tenant_id,
                                Appointment.status == "scheduled",
                                Appointment.deleted_at.is_(None),
                                Appointment.end_at <= now - timedelta(hours=AVISO_HORAS),
                            )
                            .order_by(Appointment.end_at.asc())
                        )
                    ).scalars().all()
                    corte = now - timedelta(days=CIERRE_DIAS)
                    for cita in pendientes:
                        if cita.end_at <= corte:
                            cita.status = "sin_marcar"
                            cita.updated_at = now
                            cerradas_negocio += 1
                        elif avisos_negocio < LOTE_DE_AVISOS:
                            nid = await notify(session, tenant_id, _aviso_de_cita(cita, cita.timezone or config.timezone))
                            avisos_negocio += int(nid is not None)
                avisos += avisos_negocio
                cerradas += cerradas_negocio
                await registrar(
                    tenant_id, CRON_SIN_MARCAR, acciones=avisos_negocio + cerradas_negocio,
                    resumen=f"{avisos_negocio} avisos y {cerradas_negocio} citas cerradas sin marcar",
                )
        except Exception as exc:  # un negocio con problemas no frena a los demás
            log.warning("citas_sin_marcar_fallo", tenant_id=str(tenant_id), error=type(exc).__name__)
            await registrar_fallo(tenant_id, CRON_SIN_MARCAR, error_class=type(exc).__name__)
    if avisos or cerradas:
        log.info("citas_sin_marcar", avisos=avisos, cerradas=cerradas)
    return {"avisos": avisos, "cerradas": cerradas}
