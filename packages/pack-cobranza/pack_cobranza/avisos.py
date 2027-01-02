"""Avisos de cobro del ciclo de la cuota: antes, el día y en mora (HU-COB-10, SPEC-56).

Consumen la configuración que cada cartera ya guardaba y nadie leía: `dias_anticipacion_notificacion`,
`aviso_dia_cobro` y `umbral_mora_notificacion`. En esta fase el aviso es **interno**: una sola
notificación por cartera, tipo y día para el propietario (y el gestor de la cartera), con la cuenta y
el valor, sin nombres ni teléfonos. El aviso al cliente por WhatsApp va aparte (plantillas y horario
legal) y no está en esta HU.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from .models import Cartera, CarteraConfig, Cuota, Prestamo

RECORDATORIO = "recordatorio"
DIA_DE_COBRO = "dia_de_cobro"
MORA = "mora"


@dataclass(frozen=True, slots=True)
class Aviso:
    tipo: str
    cartera_id: uuid.UUID
    cuotas: int
    clientes: int
    valor: Decimal
    fecha: date  # día al que se refiere (vencimiento, hoy o el día del aviso en mora)

    @property
    def clave(self) -> str:
        return f"cobranza_aviso:{self.tipo}:{self.cartera_id}:{self.fecha.isoformat()}"


def _pesos(valor: Decimal) -> str:
    return "$" + f"{int(valor):,}".replace(",", ".")


def texto(aviso: Aviso, dias: int = 0) -> tuple[str, str]:
    """(título, cuerpo) del aviso. Constantes de código: infraestructura, no prompts."""
    cuotas = f"{aviso.cuotas} cuota{'s' if aviso.cuotas != 1 else ''}"
    clientes = f"{aviso.clientes} cliente{'s' if aviso.clientes != 1 else ''}"
    if aviso.tipo == RECORDATORIO:
        cuando = "mañana" if dias == 1 else f"en {dias} días"
        return "Cuotas por vencer", f"{cuotas} de {clientes} vence{'n' if aviso.cuotas != 1 else ''} {cuando} ({_pesos(aviso.valor)})."
    if aviso.tipo == DIA_DE_COBRO:
        return "Hoy se cobra", f"Hoy vence{'n' if aviso.cuotas != 1 else ''} {cuotas} de {clientes} ({_pesos(aviso.valor)})."
    return "Clientes en mora", f"{clientes} supera{'n' if aviso.clientes != 1 else ''} el umbral de mora, con {cuotas} atrasada{'s' if aviso.cuotas != 1 else ''} ({_pesos(aviso.valor)})."


async def _por_vencimiento(session, tid: uuid.UUID, cartera_id: uuid.UUID, dia: date) -> tuple[int, int, Decimal]:
    fila = (
        await session.execute(
            select(func.count(Cuota.id), func.count(func.distinct(Prestamo.cliente_id)), func.coalesce(func.sum(Cuota.valor_esperado), 0))
            .join(Prestamo, Prestamo.id == Cuota.prestamo_id)
            .where(
                Cuota.tenant_id == tid, Cuota.estatus == "pendiente", Cuota.fecha_vencimiento == dia, Cuota.deleted_at.is_(None),
                Prestamo.cartera_id == cartera_id, Prestamo.estatus == "vigente", Prestamo.deleted_at.is_(None),
            )
        )
    ).one()
    return int(fila[0]), int(fila[1]), Decimal(fila[2] or 0)


async def _en_mora(session, tid: uuid.UUID, cartera_id: uuid.UUID, umbral: int) -> tuple[int, int, Decimal]:
    """Clientes con al menos `umbral` cuotas atrasadas: (cuotas, clientes, valor)."""
    por_cliente = (
        select(Prestamo.cliente_id.label("cliente"), func.count(Cuota.id).label("n"), func.sum(Cuota.valor_esperado).label("v"))
        .join(Cuota, Cuota.prestamo_id == Prestamo.id)
        .where(
            Cuota.tenant_id == tid, Cuota.estatus == "atrasada", Cuota.deleted_at.is_(None),
            Prestamo.cartera_id == cartera_id, Prestamo.estatus == "vigente", Prestamo.deleted_at.is_(None),
        )
        .group_by(Prestamo.cliente_id)
        .having(func.count(Cuota.id) >= umbral)
        .subquery()
    )
    fila = (await session.execute(select(func.coalesce(func.sum(por_cliente.c.n), 0), func.count(), func.coalesce(func.sum(por_cliente.c.v), 0)))).one()
    return int(fila[0]), int(fila[1]), Decimal(fila[2] or 0)


async def avisos_de_cartera(session, tid: uuid.UUID, cartera: Cartera, cfg: CarteraConfig | None, hoy: date) -> list[Aviso]:
    """Los avisos que corresponden hoy a la cartera según su configuración (vacío si no hay nada)."""
    if cfg is None:
        return []
    avisos: list[Aviso] = []
    dias = int(cfg.dias_anticipacion_notificacion or 0)
    if dias > 0:
        n, c, v = await _por_vencimiento(session, tid, cartera.id, hoy + timedelta(days=dias))
        if n:
            avisos.append(Aviso(RECORDATORIO, cartera.id, n, c, v, hoy + timedelta(days=dias)))
    if cfg.aviso_dia_cobro:
        n, c, v = await _por_vencimiento(session, tid, cartera.id, hoy)
        if n:
            avisos.append(Aviso(DIA_DE_COBRO, cartera.id, n, c, v, hoy))
    umbral = int(cfg.umbral_mora_notificacion or 0)
    if umbral > 0:
        n, c, v = await _en_mora(session, tid, cartera.id, umbral)
        if n:
            avisos.append(Aviso(MORA, cartera.id, n, c, v, hoy))
    return avisos
