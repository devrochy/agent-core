"""Detalle de una liquidación (pagos y abonos que la componen) y su PDF para la app del gestor."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from core.shared.dinero import format_amount
from core.shared.pdf_texto import limpio, partir, pdf_de_lineas
from core.shared.tiempo_negocio import a_local
from pack_cobranza.models import Abono, Cliente, Liquidacion, Pago, Prestamo
from pack_cobranza.recaudo import REGISTRADO_POR_ASISTENTE


def _item(fila: Pago | Abono, cliente: Cliente | None) -> dict[str, Any]:
    nombre = f"{cliente.nombre} {cliente.apellido or ''}".strip() if cliente is not None else "—"
    return {
        "id": str(fila.id), "clienteId": str(fila.cliente_id), "clienteNombre": nombre,
        "valor": float(fila.valor), "metodoPago": fila.metodo_pago,
        "fechaHora": fila.fecha_hora.isoformat(), "liquidado": False,
    }


async def detalle_de_liquidacion(session, tenant_id: uuid.UUID, liq: Liquidacion, zona: ZoneInfo) -> dict[str, list[dict[str, Any]]]:
    """Los pagos y abonos de la liquidación, con la misma ventana con que se sumó el cobrado: desde el primer día
    del periodo hasta que se generó. Los eliminados después ya no salen."""
    from pack_cobranza.admin import desde_de_liquidacion, inicio_del_dia

    # El día sale de cuándo se generó: las antiguas guardaron `fecha` en UTC y de noche quedaban con la de mañana.
    dia = a_local(liq.created_at, zona).date()
    desde = inicio_del_dia(desde_de_liquidacion(liq.periodo, dia), zona)
    prestamos = select(Prestamo.id).where(Prestamo.tenant_id == tenant_id, Prestamo.cartera_id == liq.cartera_id)
    salida: dict[str, list[dict[str, Any]]] = {}
    # El abono que anota el asistente no es dinero recibido: no suma en el cobrado y tampoco se lista.
    recibido = Abono.registrado_por.is_distinct_from(REGISTRADO_POR_ASISTENTE)
    for clave, modelo, extra in (("pagos", Pago, ()), ("abonos", Abono, (recibido,))):
        filas = (
            await session.execute(
                select(modelo, Cliente)
                .outerjoin(Cliente, (Cliente.id == modelo.cliente_id) & (Cliente.tenant_id == tenant_id))
                .where(
                    modelo.tenant_id == tenant_id,
                    modelo.prestamo_id.in_(prestamos),
                    modelo.fecha_hora >= desde,
                    modelo.fecha_hora <= liq.created_at,
                    modelo.deleted_at.is_(None),
                    *extra,
                )
                .order_by(modelo.fecha_hora)
            )
        ).all()
        salida[clave] = [_item(fila, cliente) for fila, cliente in filas]
    return salida


def lineas_de_liquidacion(
    liq: Liquidacion, cartera: str, detalle: dict[str, list[dict[str, Any]]], *, moneda: str | None, zona: ZoneInfo
) -> list[str]:
    """El contenido del PDF como líneas de texto (separado del dibujo para poder probarlo)."""
    conteos = liq.detalle or {}
    lineas = [
        f"Liquidación · {limpio(cartera)}",
        f"Periodo: {limpio(liq.periodo)}",
        f"Generada: {a_local(liq.created_at, zona):%d/%m/%Y %H:%M}",
        "",
    ]
    for etiqueta, valor in (
        ("Cobrado", liq.total_cobrado), ("Prestado", liq.total_prestado), ("Gastos", liq.total_gastos),
        (f"Comisión ({float(liq.comision_porcentaje or 0):g} %)", liq.comision_valor),
        ("Caja anterior", liq.caja_anterior), ("Caja actual", liq.caja_actual),
    ):
        lineas.append(f"{etiqueta}: {format_amount(valor or 0, moneda)}")
    if conteos:
        lineas += ["", f"Clientes: {conteos.get('pagaron', 0)} pagaron, {conteos.get('faltan', 0)} faltan"]
    for titulo, clave, vacio in (
        ("Pagos", "pagos", "Sin pagos registrados."), ("Abonos", "abonos", "Sin abonos registrados."),
    ):
        lineas += ["", f"{titulo} ({len(detalle[clave])})"]
        for i in detalle[clave]:
            hora = a_local(datetime.fromisoformat(i["fechaHora"]), zona)
            lineas.append(
                f"  {hora:%d/%m %H:%M}  {limpio(i['clienteNombre'])}: {format_amount(i['valor'], moneda)} ({limpio(i['metodoPago'])})"
            )
        if not detalle[clave]:
            lineas.append(f"  {vacio}")
    if liq.comentario:
        lineas += ["", f"Comentario: {limpio(liq.comentario)}"]
    return [parte for linea in lineas for parte in (partir(linea) if linea else [""])]


def pdf_de_liquidacion(
    liq: Liquidacion, cartera: str, detalle: dict[str, list[dict[str, Any]]], *, moneda: str | None, zona: ZoneInfo
) -> bytes:
    return pdf_de_lineas(lineas_de_liquidacion(liq, cartera, detalle, moneda=moneda, zona=zona))
