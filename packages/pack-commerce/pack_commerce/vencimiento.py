"""Vence los pedidos de la tienda que nadie pagó ni confirmó, y devuelve su stock (ADR-0235 §8, HU-TDA-06).

- Solo `origin = 'tienda'`. No mira si el negocio tiene un agente de Comercio activo: basta con que el pedido exista.
- **Antes de vencer un pago en línea se le pregunta a la pasarela**, sin ningún pedido bloqueado, y se revalida todo con
  el pedido bloqueado. Lo aprobado se aplica aquí mismo, sin esperar el evento.
- Sin respuesta clara se espera; a las 24 horas pasa a revisión con aviso, y se sigue preguntando una semana.
- Una transacción por pedido: un worker que muere a la mitad no pierde lo hecho ni repone dos veces.
- Primero lo que no necesita red, en todos los negocios. Una pasarela lenta no deja a nadie sin atender.

No se confía en el candado del cron: dos corridas a la vez dan el mismo resultado.
"""

from __future__ import annotations

import asyncio
import random
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from opentelemetry import metrics
from sqlalchemy import func, or_, select, text

from core.db.session import get_session
from core.payments import ResultadoDePago, comprobar
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from pack_commerce.estados_pedido import TIENDA, cerrar_y_reponer
from pack_commerce.models import Order
from pack_commerce.pagos_pedido import aplicar_pago, no_hay_pago, sin_respuesta
from pack_commerce.vivos import pedido_vivo

log = get_logger(__name__)
_resueltos = metrics.get_meter("agent-core").create_counter(
    "commerce_store_reservations_resolved_total",
    description="Reservas vencidas de las tiendas, por resultado (vencido, pagado, a_revision, esperando, fallos…)",
)

ESPERA_SIN_RESPUESTA = timedelta(hours=24)
INSISTE = timedelta(days=7)  # después, un pedido en revisión sin respuesta queda solo para una persona
LOTE = 100  # por negocio y pasada; lo que sobre sigue en la próxima
TOPE_CONSULTA_S = 45.0
TOPE_CONSULTA_MANUAL_S = 8.0  # alguien espera la respuesta en pantalla
PRESUPUESTO_S = 200.0  # menor que el límite de la tarea (300 s): la corrida termina sola y suelta su candado

_VENCE = func.coalesce(Order.expires_at, Order.created_at + text("interval '1 day'"))


async def _negocios() -> list[uuid.UUID]:
    """Los que tienen algo que revisar, del más atrasado al menos."""
    async with get_session() as session:
        filas = (await session.execute(text("select tenant_id from pack_commerce_reservas_vencidas()"))).scalars().all()
    return [uuid.UUID(str(f)) for f in filas]


def _pregunta_a_la_pasarela(order: Any) -> bool:
    """Si una persona ya dijo que el pago no llegó, no se vuelve a preguntar: volvería a revisión sin fin."""
    return order.payment_method == "pago_en_linea" and order.pago_consulta != "no_llego"


def _por_atender(order: Any, ahora: datetime) -> bool:
    vence = order.expires_at or order.created_at + timedelta(days=1)
    if order.origin != TIENDA or order.status != "abierto" or order.confirmed_at is not None or vence > ahora:
        return False
    if order.payment_status in ("pendiente", "rechazado"):
        return True
    return order.payment_status == "en_revision" and order.pago_consulta == "sin_respuesta" and vence > ahora - INSISTE


async def _candidatos(tenant_id: uuid.UUID, ahora: datetime) -> list[Any]:
    async with get_session() as session:
        filas = (
            await session.execute(
                select(Order)
                .where(
                    Order.tenant_id == tenant_id,
                    Order.origin == TIENDA,
                    Order.status == "abierto",
                    Order.deleted_at.is_(None),
                    Order.confirmed_at.is_(None),
                    _VENCE <= ahora,
                    or_(
                        Order.payment_status.in_(("pendiente", "rechazado")),
                        (Order.payment_status == "en_revision")
                        & (Order.pago_consulta == "sin_respuesta")
                        & (_VENCE > ahora - INSISTE),
                    ),
                )
                # Lo que se resuelve sin red primero; lo que ya está en revisión, de último: no le quita cupo a nadie.
                .order_by(Order.payment_status == "en_revision", Order.payment_method == "pago_en_linea", _VENCE)
                .limit(LOTE)
            )
        ).scalars().all()
        return [(o.id, _referencias(o), _pregunta_a_la_pasarela(o), o.payment_status == "en_revision") for o in filas]


def _referencias(order: Any) -> list[str]:
    """El número y todas sus versiones: `payment_reference` se guarda después de crear el link y puede faltar."""
    base = order.public_order_number
    return [base, *(f"{base}-r{n}" for n in range(1, (order.payment_link_version or 0) + 1))]


async def _consultar(referencias: list[str], tope_s: float) -> dict[str, Any]:
    try:
        return await asyncio.wait_for(comprobar(referencias), timeout=tope_s)
    except Exception as exc:
        log.warning("tienda_consulta_de_pago_fallo", error_type=type(exc).__name__)
        return {}


async def pago_en_la_pasarela(order_id: uuid.UUID, tenant_id: uuid.UUID | None) -> bool:
    """¿Hay un pago hecho, por el total o por otro monto? Se pregunta antes de aceptar un «no llegó» de una persona. Si
    la pasarela no responde pronto, vale lo que diga la persona."""
    async with get_session() as session:
        order = await pedido_vivo(session, order_id, tenant_id)
        if order is None or order.payment_method != "pago_en_linea" or order.payment_status != "en_revision":
            return False
        referencias = _referencias(order)
    respuestas = await _consultar(referencias, TOPE_CONSULTA_MANUAL_S)
    return any(r.estado in ("aprobado", "monto_distinto") for r in respuestas.values())


def _peor(resultados: list[Any]) -> Any:
    """Lo que manda entre las versiones del link: un pago hecho gana, y una duda impide decir que no hay pago."""
    orden = ("aprobado", "monto_distinto", "desconocido", "en_proceso", "sin_pago")
    return min(resultados, key=lambda r: orden.index(r.estado))


async def _resolver(tenant_id: uuid.UUID, order_id: uuid.UUID, resultado: Any | None, ahora: datetime) -> str:
    """Un pedido, en su transacción, con todo revalidado bajo el bloqueo. `resultado` nulo: no hacía falta preguntar."""
    async with get_session() as session:
        order = await pedido_vivo(session, order_id, tenant_id, bloquear=True)
        if order is None or not _por_atender(order, ahora):
            return "sin_cambio"  # lo pagaron, confirmaron o cancelaron entre la lectura y el bloqueo
        if resultado is None and _pregunta_a_la_pasarela(order):
            return "sin_cambio"
        estado = resultado.estado if resultado is not None else "sin_pago"
        if estado in ("aprobado", "monto_distinto"):
            await aplicar_pago(session, order, estado, monto=resultado.monto, pago=resultado.pago)
            return "pagado" if order.payment_status == "pagado" else "a_revision"
        if order.pago_consulta == "no_llego":
            estado = "sin_pago"  # una persona lo decidió mientras se consultaba: solo un pago hecho la contradice
        if estado != "sin_pago":
            vence = order.expires_at or order.created_at + timedelta(days=1)
            if order.payment_status != "en_revision" and ahora - vence >= ESPERA_SIN_RESPUESTA:
                await sin_respuesta(session, order)
                return "a_revision"
            return "esperando"
        if order.payment_status == "en_revision":
            no_hay_pago(order)
        await cerrar_y_reponer(session, order, "expirado", "Venció sin pago ni confirmación")
        return "vencido"


async def vencer_pedidos(ahora: datetime | None = None) -> dict[str, int]:
    """Una pasada por todos los negocios. Un negocio o un pedido que falla no frena a los demás."""
    ahora = ahora or datetime.now(UTC)
    fin = time.monotonic() + PRESUPUESTO_S
    total: Counter[str] = Counter()
    en_linea: list[tuple[uuid.UUID, list[Any]]] = []

    async def atender(tenant_id: uuid.UUID, order_id: uuid.UUID, resultado: Any | None) -> None:
        try:
            total[await _resolver(tenant_id, order_id, resultado, ahora)] += 1
        except Exception:
            total["fallos"] += 1
            log.exception("tienda_vencer_pedido_fallo", tenant_id=str(tenant_id), order_id=str(order_id))

    for tenant_id in await _negocios():
        try:
            async with tenant_scope(tenant_id):
                candidatos = await _candidatos(tenant_id, ahora)
                for order_id, _refs, preguntar, _ in candidatos:
                    if not preguntar and time.monotonic() < fin:
                        await atender(tenant_id, order_id, None)
        except Exception:
            total["negocios_fallidos"] += 1
            log.exception("tienda_vencer_negocio_fallo", tenant_id=str(tenant_id))
            continue
        # Lo que lleva días en revisión se pregunta aparte: ensancharía el rango y podría dejar incompleta la lista de
        # la que depende lo reciente.
        for en_revision in (False, True):
            if con_red := [c for c in candidatos if c[2] and c[3] is en_revision]:
                en_linea.append((tenant_id, con_red))

    # Al azar, y lo reciente antes: unas pasarelas lentas no dejan sin turno siempre a los mismos negocios.
    random.shuffle(en_linea)
    en_linea.sort(key=lambda grupo: grupo[1][0][3])

    for posicion, (tenant_id, candidatos) in enumerate(en_linea):
        resta = fin - time.monotonic()
        if resta <= 0:
            log.warning("tienda_vencer_sin_tiempo", negocios_pendientes=len(en_linea) - posicion)
            break
        try:
            async with tenant_scope(tenant_id):
                respuestas = await _consultar([r for c in candidatos for r in c[1]], min(TOPE_CONSULTA_S, resta))
                for order_id, refs, _, _ in candidatos:
                    await atender(
                        tenant_id, order_id, _peor([respuestas.get(r, ResultadoDePago("desconocido")) for r in refs])
                    )
        except Exception:
            total["negocios_fallidos"] += 1
            log.exception("tienda_vencer_negocio_fallo", tenant_id=str(tenant_id))
    for resultado, cuantos in total.items():
        _resueltos.add(cuantos, {"resultado": resultado})
    if total:
        log.info("tienda_pedidos_vencidos", **total)
    return dict(total)


async def atraso_s() -> float:
    """Segundos que lleva vencida la reserva más vieja sin resolver. 0 si no hay ninguna: la alerta mira este valor."""
    return await _edad("vencida_desde")


async def retenida_s() -> float:
    """Lo mismo para las que están en revisión porque la pasarela no contesta: siguen apartando stock."""
    return await _edad("retenida_desde")


async def _edad(columna: str) -> float:
    async with get_session() as session:
        edad = (
            await session.execute(
                text(f"select extract(epoch from now() - min({columna})) from pack_commerce_reservas_vencidas()")
            )
        ).scalar()
    return float(edad or 0)
