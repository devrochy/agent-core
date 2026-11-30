"""Movimientos de dinero de un préstamo: reversión al borrar, saldo por cuota y cierre (HU-COB-09, SPEC-56).

Una sola fuente para el panel (`admin_api`) y la API del gestor (`api_gestor`): antes cada una borraba
un pago, un abono o una cuota solo con `deleted_at`, y el saldo del préstamo y la caja quedaban como si
el movimiento siguiera existiendo.

Reglas:
- Borrar un pago o un abono devuelve su valor al saldo del préstamo, lo resta de la caja y, si el pago
  saldaba una cuota que ya no tiene otro pago, la deja `pendiente` (o `atrasada` si ya venció).
- El saldo es lo que falta por cobrar. Una cuota aporta al saldo su valor mientras no esté `pagada`:
  borrarla o cambiarle el valor o el estatus mueve el saldo por la diferencia. La caja no se toca:
  no se movió dinero.
- Un préstamo con saldo en cero (o con lo que sobra del redondeo de las cuotas y sin cuotas por pagar)
  pasa a `liquidado`; si el saldo vuelve a subir, vuelve a `vigente`.
"""
from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select

from .models import Caja, Cuota, Pago, Prestamo

CERO = Decimal(0)


def tolerancia(prestamo: Prestamo) -> Decimal:
    """Pesos que puede sobrar o faltar por redondear cada cuota a la unidad."""
    return Decimal(max(int(prestamo.num_cuotas or 1), 1))


def excede_saldo(prestamo: Prestamo, valor: Decimal) -> bool:
    """¿El pago o abono cobra más de lo que se debe (con la tolerancia del redondeo)?"""
    return valor > max(prestamo.saldo or CERO, CERO) + tolerancia(prestamo)


def aporte_de_cuota(valor: Decimal | None, estatus: str | None) -> Decimal:
    """Lo que la cuota todavía suma al saldo: su valor, salvo que ya esté pagada."""
    return CERO if estatus == "pagada" else Decimal(valor or 0)


async def caja_de(session, tenant_id: uuid.UUID, cartera_id: uuid.UUID) -> Caja:
    caja = (
        await session.execute(select(Caja).where(Caja.tenant_id == tenant_id, Caja.cartera_id == cartera_id))
    ).scalar_one_or_none()
    if caja is None:
        caja = Caja(tenant_id=tenant_id, cartera_id=cartera_id, saldo_inicial=CERO, saldo_actual=CERO)
        session.add(caja)
        await session.flush()
    return caja


async def sincronizar_estatus(session, prestamo: Prestamo) -> None:
    """`vigente` ↔ `liquidado` según el saldo. Un préstamo `cancelado` no se toca."""
    if prestamo.estatus not in ("vigente", "liquidado"):
        return
    saldo = prestamo.saldo or CERO
    saldado = saldo <= CERO
    if not saldado and saldo <= tolerancia(prestamo):
        por_pagar = await session.scalar(
            select(func.count())
            .select_from(Cuota)
            .where(Cuota.prestamo_id == prestamo.id, Cuota.deleted_at.is_(None), Cuota.estatus != "pagada")
        )
        saldado = not por_pagar
    prestamo.estatus = "liquidado" if saldado else "vigente"


async def revertir_movimiento(session, tenant_id: uuid.UUID, movimiento: Pago | object, *, hoy: date | None = None) -> None:
    """Deshace un pago o un abono que se borra (el llamador pone `deleted_at`)."""
    valor = Decimal(movimiento.valor or 0)  # type: ignore[attr-defined]
    prestamo = await session.get(Prestamo, movimiento.prestamo_id)  # type: ignore[attr-defined]
    if prestamo is None:
        return
    prestamo.saldo = (prestamo.saldo or CERO) + valor
    caja = await caja_de(session, tenant_id, prestamo.cartera_id)
    caja.saldo_actual = (caja.saldo_actual or CERO) - valor
    cuota_id = getattr(movimiento, "cuota_id", None)
    if cuota_id is not None:
        cuota = await session.get(Cuota, cuota_id)
        otros = await session.scalar(
            select(func.count())
            .select_from(Pago)
            .where(Pago.cuota_id == cuota_id, Pago.deleted_at.is_(None), Pago.id != movimiento.id)  # type: ignore[attr-defined]
        )
        if cuota is not None and cuota.estatus == "pagada" and not otros:
            vencida = cuota.fecha_vencimiento is not None and cuota.fecha_vencimiento < (hoy or date.today())
            cuota.estatus = "atrasada" if vencida else "pendiente"
    await sincronizar_estatus(session, prestamo)


async def ajustar_saldo_por_cuota(
    session,
    cuota: Cuota,
    *,
    valor: Decimal | None = None,
    estatus: str | None = None,
    eliminar: bool = False,
) -> None:
    """Mueve el saldo del préstamo por lo que cambia lo que la cuota aporta (valor, estatus o borrado)."""
    if cuota.prestamo_id is None:
        return  # cuota de suscripción: no cuelga de un préstamo
    prestamo = await session.get(Prestamo, cuota.prestamo_id)
    if prestamo is None:
        return
    antes = aporte_de_cuota(cuota.valor_esperado, cuota.estatus)
    despues = CERO if eliminar else aporte_de_cuota(valor if valor is not None else cuota.valor_esperado, estatus or cuota.estatus)
    prestamo.saldo = (prestamo.saldo or CERO) + (despues - antes)
    await session.flush()
    await sincronizar_estatus(session, prestamo)
