"""Cron del pack del asistente personal (HU-PERS-07): avisa los recordatorios a su hora.

Cada 15 minutos, por negocio con el pack: si el momento de una ocurrencia llegó (y no pasaron más de 24 h) emite
`personal.recordatorio` por el outbox y guarda `avisado_para` en la MISMA transacción (un reintento no lo duplica).
Los recurrentes avanzan de fecha solo cuando la ocurrencia ya pasó y su aviso salió o venció el plazo.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select, text

from core.db.session import get_session
from core.events.outbox import emit_domain
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from core.shared.tiempo_negocio import zona_del_negocio
from core.tasks.cron_negocio import debe_correr, registrar, registrar_fallo
from core.tasks.decorators import register_cron
from pack_personal import reglas
from pack_personal.aviso import EVENTO
from pack_personal.models import Recordatorio

log = get_logger(__name__)

PACK_ID = "pack_personal"
CRON_AVISOS = f"{PACK_ID}.avisos_de_recordatorios"


async def _tenant_ids() -> list[uuid.UUID]:
    """Negocios con este pack (`packs_del_negocio`, ADR-0206 §5)."""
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
            log.warning("personal_negocio_ilegible", tenant_id=str(tid), exc_info=True)
    return result


def _detalle(fila: Recordatorio) -> str:
    if fila.monto is None:
        return fila.titulo
    monto = f"{fila.monto:,.0f}".replace(",", ".") if fila.monto == int(fila.monto) else f"{fila.monto:,.2f}"
    return f"{fila.titulo} ({monto} {fila.moneda})"


async def _avisar_negocio(tenant_id: uuid.UUID, ahora: datetime, zona: ZoneInfo) -> int:
    hoy = ahora.astimezone(zona).date()
    emitidos = 0
    async with get_session() as session:
        filas = (
            await session.execute(
                select(Recordatorio)
                .where(
                    Recordatorio.tenant_id == tenant_id,
                    Recordatorio.deleted_at.is_(None),
                    # Lo que todavía puede avisar: sin esto, lo vencido que nunca se borra taparía el lote.
                    # Sin tope de filas: con un lote, los recordatorios más próximos taparían al que toca hoy.
                    Recordatorio.fecha - Recordatorio.aviso_dias_antes <= hoy + timedelta(days=1),
                    or_(Recordatorio.recurrencia != "ninguna", Recordatorio.fecha >= hoy - timedelta(days=2)),
                )
                .order_by(Recordatorio.fecha)
                .with_for_update(skip_locked=True)
            )
        ).scalars().all()
        for fila in filas:
            # Filas anteriores al límite del aviso previo (semanal ≤ 6, mensual ≤ 27): se acotan al avisar.
            dias = reglas.acotar_aviso(fila.aviso_dias_antes, fila.recurrencia)
            momento = reglas.momento(fila.fecha, fila.hora, dias, zona)
            if reglas.toca(momento, avisado_para=fila.avisado_para, ahora=ahora):
                emitidos += int(
                    await emit_domain(
                        session,
                        tenant_id=tenant_id,
                        topic=EVENTO,
                        dedupe_key=f"pers_rec:{fila.id}:{momento.isoformat()}",
                        payload={
                            "customer_id": str(fila.customer_id),
                            "agent_id": str(fila.agent_id),
                            "recordatorio_id": str(fila.id),
                            "momento": f"{momento:%Y%m%dT%H%MZ}",
                            "recordatorio": {
                                "titulo": fila.titulo,
                                "fecha": fila.fecha.isoformat(),
                                "detalle": _detalle(fila),
                            },
                        },
                    )
                )
                fila.avisado_para = momento
            fila.fecha = reglas.avanzar(
                fila.fecha, fila.recurrencia, fila.dia_ancla,
                momento_=momento, avisado_para=fila.avisado_para, ahora=ahora, hoy=hoy,
            )
    return emitidos


@register_cron(PACK_ID, "*/15 * * * *")
async def avisos_de_recordatorios() -> None:
    await _avisos_de_recordatorios(datetime.now(UTC))


async def _avisos_de_recordatorios(ahora: datetime) -> int:
    total = 0
    for tenant_id in await _tenant_ids():
        async with tenant_scope(tenant_id):
            try:
                if not await debe_correr(tenant_id, CRON_AVISOS, ahora=ahora):
                    continue
                n = await _avisar_negocio(tenant_id, ahora, await zona_del_negocio(tenant_id))
                await registrar(tenant_id, CRON_AVISOS, acciones=n, resumen=f"{n} avisos emitidos")
                total += n
            except Exception as exc:
                log.error("personal_avisos_fallo", tenant_id=str(tenant_id), exc_info=True)
                await registrar_fallo(tenant_id, CRON_AVISOS, error_class=type(exc).__name__)
    return total
