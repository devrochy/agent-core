"""Cron jobs de pack-cobranza.

- `marcar_mora`: pasa las cuotas vencidas a `atrasada` y actualiza el color de
  riesgo del cliente (blanco/azul/rojo). Corre de madrugada.
- `cierre_diario`: congela el reporte diario + snapshot de KPIs de cada cartera
  (idempotente por fecha). El mismo `snapshot_cartera` lo usa el botón del panel.
- `purgar_posiciones`: borra las posiciones en vivo del gestor con más de 30 días
  (HU-COB-11, ADR-0232: excepción declarada a la invariante 8).

El decorador `@register_cron` salta automáticamente si el pack está inactivo.
El filtro por tenant habilitado es explícito (`_tenant_ids`, ADR-0019).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import delete, func, select, text, update

from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from core.shared.tiempo_negocio import hoy_del_negocio
from core.tasks.cron_negocio import debe_correr, registrar
from core.tasks.decorators import register_cron
from pack_cobranza.models import (
    Abono,
    Cartera,
    CarteraApertura,
    CarteraConfig,
    CarteraEstadisticasSnapshot,
    Cliente,
    Cuota,
    Gasto,
    Gestor,
    Pago,
    Prestamo,
    ReporteDiario,
    Suscripcion,
    Visita,
)

log = get_logger(__name__)

PACK_ID = "pack_cobranza"

CRON_MORA = f"{PACK_ID}.marcar_mora"
CRON_CIERRE = f"{PACK_ID}.cierre_diario"
CRON_CARGOS = f"{PACK_ID}.generar_cargos_suscripcion"
CRON_AVISOS = f"{PACK_ID}.avisos_de_cobro"
CRON_PURGA_POSICIONES = f"{PACK_ID}.purgar_posiciones"


async def _tenant_ids() -> list[uuid.UUID]:
    """Tenants con este pack entre los packs del negocio (`packs_del_negocio`, ADR-0206 §5)."""
    from core.agents.instalaciones_agente import packs_del_negocio

    async with get_session() as session:
        rows = (
            await session.execute(text("select id from tenants where deleted_at is null"))
        ).scalars().all()

    result: list[uuid.UUID] = []
    for raw in rows:
        tid = uuid.UUID(str(raw))
        try:
            async with tenant_scope(tid):
                if PACK_ID in await packs_del_negocio(tid):
                    result.append(tid)
        except Exception as exc:
            log.warning(
                "cobranza_tenant_scope_failed", tenant_id=str(tid), error=type(exc).__name__
            )
            continue
    return result


@register_cron("pack_cobranza", "0 * * * *")
async def marcar_mora() -> None:
    """Marca cuotas vencidas como `atrasada` y recalcula el color de riesgo del cliente."""
    hoy = await hoy_del_negocio()
    for tenant_id in await _tenant_ids():
        async with tenant_scope(tenant_id):
            if not await debe_correr(tenant_id, CRON_MORA):
                continue
            async with get_session() as session:
                resultado = await session.execute(
                    update(Cuota)
                    .where(
                        Cuota.tenant_id == tenant_id,
                        Cuota.estatus == "pendiente",
                        Cuota.fecha_vencimiento < hoy,
                    )
                    .values(estatus="atrasada")
                )
                # Recalcula color de riesgo: rojo si tiene cuotas atrasadas.
                clientes = (
                    await session.execute(
                        select(Cliente).where(
                            Cliente.tenant_id == tenant_id, Cliente.deleted_at.is_(None)
                        )
                    )
                ).scalars().all()
                for cliente in clientes:
                    prestamos = (
                        await session.execute(
                            select(Prestamo.id).where(
                                Prestamo.tenant_id == tenant_id,
                                Prestamo.cliente_id == cliente.id,
                                Prestamo.estatus == "vigente",
                            )
                        )
                    ).scalars().all()
                    if not prestamos:
                        nuevo = "blanco"
                    else:
                        atrasadas = (
                            await session.execute(
                                select(Cuota.id).where(
                                    Cuota.tenant_id == tenant_id,
                                    Cuota.prestamo_id.in_(prestamos),
                                    Cuota.estatus == "atrasada",
                                )
                            )
                        ).scalars().all()
                        nuevo = "rojo" if atrasadas else "azul"
                    if cliente.color_riesgo != nuevo:
                        cliente.color_riesgo = nuevo
            acciones = int(resultado.rowcount or 0)
            await registrar(
                tenant_id, CRON_MORA, acciones=acciones,
                resumen=f"{acciones} cuotas en mora",
            )
            log.info("cobranza_mora_actualizada", tenant_id=str(tenant_id))


@register_cron("pack_cobranza", "40 8 * * *")
async def purgar_posiciones() -> None:
    """Borra las posiciones en vivo del gestor que pasaron la retención (30 días), negocio por negocio.

    No es configurable por el negocio: es la promesa del aviso de privacidad que ve el gestor.
    """
    from pack_cobranza.en_campo import LOTE_PURGA, purgar_posiciones_viejas

    ahora = datetime.now(UTC)
    for tenant_id in await _tenant_ids():
        borradas = 0
        async with tenant_scope(tenant_id):
            while True:
                async with get_session() as session:
                    n = await purgar_posiciones_viejas(session, tenant_id, ahora)
                borradas += n
                if n < LOTE_PURGA:
                    break
            await registrar(
                tenant_id, CRON_PURGA_POSICIONES, acciones=borradas,
                resumen=f"{borradas} posiciones del gestor con más de 30 días borradas",
            )
        if borradas:
            log.info("cobranza_posiciones_purgadas", tenant_id=str(tenant_id), borradas=borradas)


async def _suma(session, stmt) -> Decimal:
    return Decimal(await session.scalar(stmt) or 0)


async def snapshot_cartera(session, tenant_id: uuid.UUID, cartera: Cartera, hoy: date | None = None) -> None:
    """Congela el reporte diario y las estadísticas de una cartera (idempotente por fecha).

    Reutilizado por el cron `cierre_diario` y por el botón "Generar cierre" del panel.
    """
    d = hoy or date.today()
    desde = datetime(d.year, d.month, d.day, tzinfo=UTC)
    tid = tenant_id
    prestamo_ids = (await session.execute(select(Prestamo.id).where(Prestamo.tenant_id == tid, Prestamo.cartera_id == cartera.id))).scalars().all()
    cobrado = await _suma(session, select(func.coalesce(func.sum(Pago.valor), 0)).where(Pago.tenant_id == tid, Pago.prestamo_id.in_(prestamo_ids), Pago.fecha_hora >= desde, Pago.deleted_at.is_(None)))
    cobrado += await _suma(session, select(func.coalesce(func.sum(Abono.valor), 0)).where(Abono.tenant_id == tid, Abono.prestamo_id.in_(prestamo_ids), Abono.fecha_hora >= desde, Abono.deleted_at.is_(None)))
    prestado = await _suma(session, select(func.coalesce(func.sum(Prestamo.valor), 0)).where(Prestamo.tenant_id == tid, Prestamo.cartera_id == cartera.id, Prestamo.fecha_otorgado == d, Prestamo.deleted_at.is_(None)))
    visitas = (await session.execute(select(Visita).where(Visita.tenant_id == tid, Visita.cartera_id == cartera.id, Visita.fecha == d, Visita.deleted_at.is_(None)))).scalars().all()
    apertura = (await session.execute(select(CarteraApertura).where(CarteraApertura.tenant_id == tid, CarteraApertura.cartera_id == cartera.id, CarteraApertura.fecha == d).order_by(CarteraApertura.created_at.desc()).limit(1))).scalar_one_or_none()
    # Idempotencia: reemplaza el snapshot previo del mismo día.
    await session.execute(delete(ReporteDiario).where(ReporteDiario.tenant_id == tid, ReporteDiario.cartera_id == cartera.id, ReporteDiario.fecha == d))
    await session.execute(delete(CarteraEstadisticasSnapshot).where(CarteraEstadisticasSnapshot.tenant_id == tid, CarteraEstadisticasSnapshot.cartera_id == cartera.id, CarteraEstadisticasSnapshot.fecha == d))
    session.add(
        ReporteDiario(
            tenant_id=tid, cartera_id=cartera.id, fecha=d, cobrado=cobrado, prestado=prestado,
            clientes_visitados=[str(v.cliente_id) for v in visitas],
            clientes_sin_pago=[str(v.cliente_id) for v in visitas if v.resultado != "pago"],
            hora_inicio=apertura.hora_inicio if apertura else None,
            hora_fin=datetime.now(UTC).strftime("%H:%M"),
        )
    )
    clientes = await session.scalar(select(func.count()).select_from(Cliente).where(Cliente.tenant_id == tid, Cliente.cartera_id == cartera.id, Cliente.deleted_at.is_(None)))
    vigentes = await session.scalar(select(func.count()).select_from(Prestamo).where(Prestamo.tenant_id == tid, Prestamo.cartera_id == cartera.id, Prestamo.estatus == "vigente", Prestamo.deleted_at.is_(None)))
    saldo = await _suma(session, select(func.coalesce(func.sum(Cuota.valor_esperado), 0)).where(Cuota.tenant_id == tid, Cuota.prestamo_id.in_(prestamo_ids), Cuota.estatus.in_(("pendiente", "atrasada")), Cuota.deleted_at.is_(None)))
    mora = await _suma(session, select(func.coalesce(func.sum(Cuota.valor_esperado), 0)).where(Cuota.tenant_id == tid, Cuota.prestamo_id.in_(prestamo_ids), Cuota.estatus == "atrasada", Cuota.deleted_at.is_(None)))
    gastos = await _suma(session, select(func.coalesce(func.sum(Gasto.valor), 0)).where(Gasto.tenant_id == tid, Gasto.cartera_id == cartera.id, Gasto.deleted_at.is_(None)))
    from pack_cobranza.estadisticas import conteos_cartera

    conteos = await conteos_cartera(session, tid, cartera.id)
    session.add(
        CarteraEstadisticasSnapshot(
            tenant_id=tid, cartera_id=cartera.id, fecha=d,
            datos={"clientes": int(clientes or 0), "prestamos_vigentes": int(vigentes or 0), "saldo": float(saldo), "mora": float(mora), "gastos": float(gastos), "cobrado_dia": float(cobrado), "conteos": conteos},
        )
    )


@register_cron("pack_cobranza", "55 * * * *")
async def cierre_diario() -> None:
    """Congela reporte diario + estadísticas de cada cartera (idempotente por fecha)."""
    for tenant_id in await _tenant_ids():
        async with tenant_scope(tenant_id):
            if not await debe_correr(tenant_id, CRON_CIERRE):
                continue
            async with get_session() as session:
                carteras = (await session.execute(select(Cartera).where(Cartera.tenant_id == tenant_id, Cartera.deleted_at.is_(None)))).scalars().all()
                hoy = await hoy_del_negocio()
                for cartera in carteras:
                    await snapshot_cartera(session, tenant_id, cartera, hoy)
            await registrar(
                tenant_id, CRON_CIERRE, acciones=len(carteras),
                resumen=f"{len(carteras)} carteras cerradas",
            )
            log.info("cobranza_cierre_diario", tenant_id=str(tenant_id))


def fecha_cargo(dia: int, desde: date, *, estricto: bool = True) -> date:
    """Primera fecha con día `dia` (1..28) en/después de `desde` (ADR-0082).

    `estricto=True` exige una fecha POSTERIOR (para avanzar el período); `False`
    permite el mismo día (alta de la suscripción). Puro y determinista.
    """
    dia = min(max(int(dia or 1), 1), 28)
    year, month = desde.year, desde.month
    candidato = date(year, month, dia)
    if candidato < desde or (estricto and candidato == desde):
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        candidato = date(year, month, dia)
    return candidato


@register_cron("pack_cobranza", "10 * * * *")
async def generar_cargos_suscripcion() -> None:
    """Genera el cargo del período de cada suscripción activa vencida (ADR-0082).

    Crea una `Cuota` (sin préstamo, con `suscripcion_id`) por el valor del período
    y avanza `proximo_cargo` al siguiente ciclo. Idempotente por período: la próxima
    corrida solo genera cuando el `proximo_cargo` vuelve a vencer.
    """
    hoy = await hoy_del_negocio()
    for tenant_id in await _tenant_ids():
        async with tenant_scope(tenant_id):
            if not await debe_correr(tenant_id, CRON_CARGOS):
                continue
            async with get_session() as session:
                subs = (
                    await session.execute(
                        select(Suscripcion).where(
                            Suscripcion.tenant_id == tenant_id,
                            Suscripcion.estado == "activa",
                            Suscripcion.deleted_at.is_(None),
                            Suscripcion.proximo_cargo.isnot(None),
                            Suscripcion.proximo_cargo <= hoy,
                        )
                    )
                ).scalars().all()
                for sub in subs:
                    generadas = (
                        await session.execute(
                            select(func.count())
                            .select_from(Cuota)
                            .where(Cuota.tenant_id == tenant_id, Cuota.suscripcion_id == sub.id)
                        )
                    ).scalar_one()
                    session.add(
                        Cuota(
                            tenant_id=tenant_id,
                            suscripcion_id=sub.id,
                            prestamo_id=None,
                            numero_cuota=int(generadas) + 1,
                            valor_esperado=Decimal(sub.valor_periodo or 0),
                            fecha_vencimiento=sub.proximo_cargo,
                            estatus="pendiente",
                        )
                    )
                    sub.proximo_cargo = fecha_cargo(int(sub.dia_facturacion or 1), sub.proximo_cargo)
            await registrar(
                tenant_id, CRON_CARGOS, acciones=len(subs),
                resumen=f"{len(subs)} cargos generados",
            )
            log.info("cobranza_cargos_suscripcion", tenant_id=str(tenant_id), generadas=len(subs))


async def _notificar_avisos(tenant_id: uuid.UUID, cartera: Cartera, avisos, admin_gestor: uuid.UUID | None, dias: int) -> int:
    """Una notificación por aviso; el dedupe del centro de notificaciones evita repetirla si el cron corre dos veces."""
    from core.notifications.service import notify_standalone
    from core.notifications.spec import NotificationSpec
    from pack_cobranza import avisos as _avisos

    enviados = 0
    for aviso in avisos:
        titulo, cuerpo = _avisos.texto(aviso, dias)
        nid = await notify_standalone(
            tenant_id,
            NotificationSpec(
                event_key=f"cobranza.aviso_{aviso.tipo}",
                category="cobros",
                severity="warning" if aviso.tipo == _avisos.MORA else "info",
                title=titulo,
                body=f"{cartera.nombre}: {cuerpo}",
                dedupe_key=aviso.clave,
                section="pack_cobranza",
                audience_admin_id=admin_gestor,
                data={"type": f"cobranza.aviso_{aviso.tipo}", "carteraId": str(cartera.id), "cuotas": aviso.cuotas, "clientes": aviso.clientes},
                target={"entity": "cobranza", "id": None, "section": "pack_cobranza"},
            ),
        )
        enviados += 1 if nid is not None else 0
    return enviados


@register_cron("pack_cobranza", "20 * * * *")
async def avisos_de_cobro() -> None:
    """Avisos internos del ciclo de cobro según la configuración de cada cartera (HU-COB-10)."""
    from pack_cobranza import avisos as _avisos

    hoy = await hoy_del_negocio()
    for tenant_id in await _tenant_ids():
        async with tenant_scope(tenant_id):
            if not await debe_correr(tenant_id, CRON_AVISOS):
                continue
            pendientes: list[tuple[Cartera, list, uuid.UUID | None, int]] = []
            async with get_session() as session:
                carteras = (await session.execute(select(Cartera).where(Cartera.tenant_id == tenant_id, Cartera.deleted_at.is_(None)))).scalars().all()
                for cartera in carteras:
                    cfg = (await session.execute(select(CarteraConfig).where(CarteraConfig.tenant_id == tenant_id, CarteraConfig.cartera_id == cartera.id))).scalar_one_or_none()
                    avisos = await _avisos.avisos_de_cartera(session, tenant_id, cartera, cfg, hoy)
                    if not avisos:
                        continue
                    admin_gestor = None
                    if cartera.gestor_id is not None:
                        gestor = await session.get(Gestor, cartera.gestor_id)
                        admin_gestor = gestor.admin_id if gestor is not None else None
                    pendientes.append((cartera, avisos, admin_gestor, int(cfg.dias_anticipacion_notificacion or 0)))
            enviados = 0
            for cartera, avisos, admin_gestor, dias in pendientes:
                enviados += await _notificar_avisos(tenant_id, cartera, avisos, admin_gestor, dias)
            await registrar(tenant_id, CRON_AVISOS, acciones=enviados, resumen=f"{enviados} avisos de cobro")
            log.info("cobranza_avisos_de_cobro", tenant_id=str(tenant_id), avisos=enviados)
