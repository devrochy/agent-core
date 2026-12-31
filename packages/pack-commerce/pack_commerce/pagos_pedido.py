"""Pago de un pedido: el único módulo que cambia `payment_status` (ADR-0235 §7 y su adenda de HU-TDA-06).

Lo usan el webhook de la pasarela, el comprobante de transferencia, la revisión manual y la entrega de un contra
entrega, para pedidos de cualquier origen. Quien llama entrega el pedido YA bloqueado (`FOR UPDATE`): así un aviso
de pago y una cancelación al mismo tiempo se aplican uno detrás del otro.

- `aplicar_pago`: lo que llega solo (pasarela o comprobante). Repetirlo no cambia nada ni avisa dos veces.
- `resolver_pago`: lo que decide una persona. Lanza `PagoNoPermitido` cuando el pedido no lo admite.
- `cobrar_al_entregar`: la contraentrega queda pagada al entregarse.

Todo ocurre en la transacción de quien llama, con `order.paid` en el outbox.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from core.shared.logger import get_logger

log = get_logger(__name__)

# Estados del pedido en los que un pago ya no se da por bueno sin más.
CERRADOS = ("cancelado", "expirado")
# Con el pago así no se cobra otra vez ni crece el pedido: hay plata por aclarar o ya devuelta.
SIN_COBRO = ("en_revision", "devuelto")

Llega = Literal["aprobado", "rechazado", "en_revision", "monto_distinto"]
Accion = Literal["confirmar", "rechazar", "marcar_pagado", "aceptar_pago", "registrar_devolucion", "no_llego"]
# Acciones que exigen decir por qué: cambian plata que ya se movió o contradicen lo que dijo el cliente.
CON_MOTIVO = ("rechazar", "aceptar_pago", "registrar_devolucion", "no_llego")


# Identidad de un pago que se dio por bueno con una foto: no la dio quien lo cobró.
COMPROBANTE = "comprobante:"
# Para corregir una transferencia rechazada (ADR-0235 §10). Una sola vez por pedido.
PLAZO_PARA_CORREGIR = timedelta(hours=24)


class PagoNoPermitido(Exception):
    """El pedido no admite esa acción. `code` es estable (contrato de la API); el mensaje es para la persona."""

    def __init__(self, code: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.code = code
        self.mensaje = mensaje


MetodoCobrado = Literal["efectivo", "datafono", "transferencia"]


@dataclass(frozen=True)
class Cobro:
    """Cómo pagó el cliente, según quien lo registra a mano (HU-MOS-02). El cambio lo calcula el servidor."""

    metodo: MetodoCobrado
    clave: str  # `Idempotency-Key` de la petición
    referencia: str | None = None
    recibido: Decimal | None = None

    def ya_registrado(self, order: Any) -> bool:
        """¿Es un reintento de un cobro ya registrado? Vale aunque el pago haya cambiado después (una devolución)."""
        if order.payment_idempotency_key != self.clave:
            return False
        if (order.paid_method, order.paid_reference, order.cash_received) != (self.metodo, self.referencia, self.recibido):
            raise PagoNoPermitido("idempotency_key_en_uso", "Esa clave ya se usó con otro contenido.")
        return True


async def aplicar_pago(
    session: Any,
    order: Any,
    llega: Llega,
    *,
    motivo: str | None = None,
    monto: float | None = None,
    pago: str = "",
    da_plazo: bool = False,
) -> str:
    """Aplica lo que informó la pasarela o la lectura del comprobante. Devuelve el `payment_status` que quedó.

    `monto` se compara con el total del pedido bloqueado (ADR-0087 §3): si no cuadra, un aprobado no paga. `pago`
    identifica el pago en quien lo cobró, para que una reentrega no repita el aviso. `da_plazo`: el rechazo es de una
    transferencia buena por menos dinero, y se puede completar.
    """
    previo = order.payment_status
    if llega == "aprobado" and monto is not None and not monto_cuadra(monto, order.total):
        log.warning("order_payment_amount_mismatch", order_id=str(order.id), expected=float(order.total), received=monto)
        llega = "monto_distinto"
    if previo == "pagado":
        if llega == "rechazado":
            log.info("order_payment_rejected_after_paid", order_id=str(order.id))
        elif llega == "monto_distinto" or (llega == "aprobado" and _otro(order, pago)):
            # No es el que ya lo pagó: es otra plata.
            await avisar(session, order, "otro_pago", clave=f"{order.id}:{pago}")
        elif llega == "aprobado" and pago and not order.pago_aplicado and _lo_marco_alguien(order, pago):
            # Puede ser el pago que esa persona ya había visto, o uno más: solo ella lo sabe.
            order.pago_aplicado = pago
            await avisar(session, order, "pago_tras_marcar", clave=f"{order.id}:{pago}")
        return previo
    if previo == "devuelto":
        # Final. Otro pago sobre un pedido ya devuelto es plata nueva que alguien tiene que mirar.
        if llega in ("aprobado", "monto_distinto") and not (pago and pago == order.pago_aplicado):
            await avisar(session, order, "pago_tras_devolucion", clave=f"{order.id}:{pago}")
        return previo
    if llega == "rechazado":
        if previo != "en_revision":  # un rechazo automático no tapa un pago que una persona está revisando
            _poner(order, "rechazado", motivo or "La pasarela rechazó el pago")
            if da_plazo:
                _dar_plazo_para_corregir(order)
        return order.payment_status
    if llega == "en_revision":
        if previo != "en_revision":
            _poner(order, "en_revision", motivo)
        return order.payment_status
    if llega == "monto_distinto":
        if order.origin != "tienda":
            # El pedido no cambia (ADR-0235 §7): el agente puede seguir cobrando el total correcto. Pero se avisa.
            if order.status not in CERRADOS:  # ahí está por qué se cerró
                order.status_reason = "Llegó un pago por un monto distinto al total"
            await avisar(session, order, "monto_distinto", clave=f"{order.id}:{pago}")
            return previo
        if previo == "en_revision" and _otro(order, pago):
            await avisar(session, order, "otro_pago", clave=f"{order.id}:{pago}")
            return previo
        await _a_revision(session, order, "Llegó un pago por un monto distinto al total", "monto_distinto", pago)
        return order.payment_status
    if previo == "en_revision" and _otro(order, pago):
        # La revisión es por otro pago: este no la resuelve.
        await avisar(session, order, "otro_pago", clave=f"{order.id}:{pago}")
        return previo
    if order.status == "expirado":
        await reabrir(session, order)
    if order.status in CERRADOS:
        await _a_revision(session, order, f"Llegó un pago con el pedido {order.status}", f"pedido_{order.status}", pago)
        return order.payment_status
    await _pagar(session, order, motivo, pago=pago)
    return order.payment_status


async def resolver_pago(
    session: Any,
    order: Any,
    accion: Accion,
    *,
    nota: str = "",
    actor: uuid.UUID | None = None,
    cobro: Cobro | None = None,
) -> str:
    """Aplica la decisión de una persona del negocio. Devuelve el `payment_status` que quedó.

    `cobro` acompaña a `marcar_pagado` cuando se sabe cómo pagó: un pedido ya pagado o con un pago en revisión no lo admite.
    """
    previo = order.payment_status
    if cobro is not None:
        if previo == "pagado":
            raise PagoNoPermitido("already_paid", "El pedido ya está pagado.")
        if previo == "en_revision":  # hay plata por aclarar: otro cobro la taparía
            raise PagoNoPermitido("payment_in_review", "Este pedido tiene un pago en revisión. Primero resuélvelo.")
    if not nota and (accion in CON_MOTIVO or (accion == "marcar_pagado" and previo == "en_revision")):
        raise PagoNoPermitido("missing_reason", "Escribe el motivo.")
    if previo == "devuelto":
        raise PagoNoPermitido("already_refunded", "La devolución de este pago ya quedó registrada: no cambia.")

    if accion in ("confirmar", "marcar_pagado"):
        if order.status in CERRADOS:
            raise PagoNoPermitido(
                "order_closed", f"El pedido está {order.status}. Primero reábrelo y después marca el pago."
            )
        await _pagar(session, order, nota or _MOTIVO[accion], actor, cobro=cobro)
    elif accion == "rechazar":
        if previo == "pagado":
            raise PagoNoPermitido("already_paid", "El pedido ya está pagado: no se rechaza desde aquí.")
        _poner(order, "rechazado", nota, actor)
        _dar_plazo_para_corregir(order)
    elif accion == "registrar_devolucion":
        if previo != "en_revision" and not (previo == "pagado" and order.status in CERRADOS):
            raise PagoNoPermitido(
                "not_refundable",
                "Solo se registra la devolución de un pago en revisión, o de un pedido pagado que se canceló o venció.",
            )
        if order.status in ("abierto", "despachado"):
            from pack_commerce.estados_pedido import cerrar_y_reponer

            await cerrar_y_reponer(session, order, "cancelado", "Pago devuelto", actor=actor)
        _poner(order, "devuelto", nota, actor)
    else:
        if previo != "en_revision":
            raise PagoNoPermitido("not_in_review", "El pago de este pedido ya no está en revisión. Actualiza la página.")
        if accion == "no_llego":
            _poner(order, "rechazado", nota, actor)
            order.pago_consulta = "no_llego"  # manda sobre lo automático: el cron vence sin volver a preguntar
            if _por_transferencia_de_tienda(order):
                # Aquí mismo y no en el cron: otra foto entretanto volvería a apartar las unidades.
                from pack_commerce.estados_pedido import cerrar_y_reponer

                order.expires_at = datetime.now(UTC)
                if order.status == "abierto":
                    await cerrar_y_reponer(session, order, "expirado", "El pago no llegó")
        else:
            from pack_commerce.estados_pedido import sin_datos_del_comprador

            if order.status in CERRADOS and sin_datos_del_comprador(order):
                raise PagoNoPermitido(
                    "buyer_data_deleted", "Los datos de este comprador ya se borraron. Devuelve el dinero y registra la devolución."
                )
            if order.status in CERRADOS and not await reabrir(session, order):
                raise PagoNoPermitido(
                    "out_of_stock", "Ya no hay unidades para este pedido. Repón el inventario o registra la devolución."
                )
            await _pagar(session, order, nota, actor)
    log.info("order_payment_resuelto", order_id=str(order.id), accion=accion, antes=previo, queda=order.payment_status)
    return order.payment_status


def monto_cuadra(monto: Any, total: Any) -> bool:
    return abs(round(float(total), 2) - round(float(monto), 2)) <= 0.01


def reabre_devuelto(order: Any, nuevo: str) -> bool:
    """Un pedido con el pago devuelto no vuelve a abrirse (ADR-0235 §7): para comprar otra vez se hace otro pedido."""
    return order.payment_status == "devuelto" and order.status in CERRADOS and nuevo not in CERRADOS


def cobrar_al_entregar(order: Any, actor: uuid.UUID | None = None) -> None:
    """Contra entrega: se cobra al entregar. No emite `order.paid`: la factura sale de `order.delivered`."""
    if order.payment_status == "pendiente":
        _poner(order, "pagado", "Cobrado al entregar", actor)


async def reabrir(session: Any, order: Any) -> bool:
    """Vuelve a dejar `abierto` un pedido cancelado o vencido, tomando el stock que había devuelto. `False` si no
    alcanza: el pedido sigue cerrado."""
    from pack_commerce.estados_pedido import sin_datos_del_comprador, tomar_de_nuevo

    if sin_datos_del_comprador(order):
        return False  # no hay a quién entregarle: el pago lo decide una persona
    if not await tomar_de_nuevo(session, order):
        return False
    order.status = "abierto"
    order.status_changed_at = datetime.now(UTC)
    return True


# ------------------------------------------------------------------ interno
_MOTIVO = {"confirmar": "Comprobante confirmado", "marcar_pagado": "Marcado pagado"}


def _poner(order: Any, estado: str, motivo: str | None, actor: uuid.UUID | None = None) -> None:
    ahora = datetime.now(UTC)
    order.payment_status = estado
    order.payment_status_changed_by = actor
    order.payment_status_changed_at = ahora
    order.payment_status_reason = motivo
    if estado == "rechazado":
        order.pago_aplicado = None  # ese pago no llegó: el próximo es el bueno
    if estado == "pagado":
        order.expires_at = None
        order.paid_by, order.paid_at = actor, ahora
    if estado != "rechazado" or order.pago_consulta == "sin_respuesta":
        # Un rechazo automático posterior no borra el «no llegó» de una persona.
        order.pago_consulta = None
    # La sincronización y la actividad del cliente toman `status_changed_at` como marca de cambio.
    order.status_changed_at = ahora
    log.info("order_payment_status_updated", order_id=str(order.id), payment_status=estado)


def _por_transferencia_de_tienda(order: Any) -> bool:
    return order.origin == "tienda" and order.payment_method == "transferencia"


def _dar_plazo_para_corregir(order: Any) -> None:
    """24 horas desde el primer rechazo. Un rechazo posterior no da más: el pedido aparta unidades."""
    if (
        not _por_transferencia_de_tienda(order)
        or order.linked_at is None
        or order.transfer_rejected_at is not None
        or order.status != "abierto"
        or order.pago_consulta == "no_llego"
    ):
        return
    ahora = datetime.now(UTC)
    order.transfer_rejected_at = ahora
    order.expires_at = max(order.expires_at or ahora, ahora + PLAZO_PARA_CORREGIR)


def nuevo_intento(order: Any) -> None:
    """El comprador vuelve a la pasarela: «rechazado» era del intento anterior. Lo que decidió una persona no se toca."""
    if order.payment_status == "rechazado" and order.payment_status_changed_by is None:
        _poner(order, "pendiente", None)


def _otro(order: Any, pago: str) -> bool:
    """Un pago con identidad distinta de la que ya tiene el pedido. Sin las dos no se afirma nada, y dos capturas de
    una transferencia no prueban dos transferencias."""
    if not pago or not order.pago_aplicado or pago == order.pago_aplicado:
        return False
    return not (pago.startswith(COMPROBANTE) and order.pago_aplicado.startswith(COMPROBANTE))


def _lo_marco_alguien(order: Any, pago: str) -> bool:
    """Lo cobró una persona y ahora llega otro pago. Con método registrado vale para cualquier pedido: el agente crea
    links también para los que no se acordaron en línea. La foto de una transferencia ya registrada no es otro pago."""
    if order.payment_status_changed_by is None:
        return False
    if order.paid_method == "transferencia" and pago.startswith(COMPROBANTE):
        return False
    return order.payment_method == "pago_en_linea" or order.paid_method is not None


async def _pagar(
    session: Any,
    order: Any,
    motivo: str | None,
    actor: uuid.UUID | None = None,
    *,
    pago: str = "",
    cobro: Cobro | None = None,
) -> None:
    if order.payment_status == "pagado":
        return
    if cobro is not None:
        _anotar_cobro(order, cobro)  # antes de emitir `order.paid`: su foto lleva el método con el que se pagó
    order.pago_aplicado = pago or order.pago_aplicado
    from pack_commerce.module import CRMModule

    _poner(order, "pagado", motivo, actor)
    from pack_commerce.tienda import comprador

    await comprador.contar(session, order)
    await CRMModule._emitir_pedido_pagado(session, order.tenant_id, order)
    sin_nadie = actor is None and order.payment_method in ("pago_en_linea", "transferencia")
    if order.origin == "tienda" and sin_nadie and order.deleted_at is None:
        await _avisar_pagado(session, order)


def _anotar_cobro(order: Any, cobro: Cobro) -> None:
    if cobro.recibido is not None:
        cambio = cobro.recibido - Decimal(str(order.total))
        if cambio < 0:
            raise PagoNoPermitido("insufficient_cash", "El valor recibido es menor que el total del pedido.")
        order.cash_received, order.cash_change = cobro.recibido, cambio
    order.paid_method = cobro.metodo
    order.paid_reference = cobro.referencia
    order.payment_idempotency_key = cobro.clave


async def _avisar_pagado(session: Any, order: Any) -> None:
    """Nadie del negocio vio este pago: al crear el pedido se le dijo que no lo despachara todavía."""
    from core.notifications.service import notify
    from core.notifications.spec import NotificationSpec

    titulo, cuerpo = "Pagaron un pedido de tu tienda", f"El pedido {order.public_order_number} ya está pagado. Puedes prepararlo."
    if order.payment_method == "transferencia":
        titulo = "Llegó un comprobante que coincide"
        cuerpo = (
            f"El comprobante del pedido {order.public_order_number} de tu tienda coincide con el total. "
            "Verifica en tu banco que el dinero llegó antes de despacharlo."
        )
    await notify(
        session,
        order.tenant_id,
        NotificationSpec(
            event_key="commerce.pedido_pagado",
            category="ventas",
            severity="success",
            title=titulo,
            body=cuerpo,
            dedupe_key=f"pedido_pagado:{order.id}",
            section="pack_commerce",
            data={"kind": "pedido_pagado", "order_id": str(order.id)},
            target={"entity": "pedido", "id": str(order.id), "section": "pack_commerce"},
        ),
    )


async def sin_respuesta(session: Any, order: Any) -> None:
    """La pasarela lleva un día sin decir si alguien pagó: lo mira una persona. El cron sigue preguntando."""
    _poner(order, "en_revision", "La pasarela no responde si este pedido se pagó")
    order.pago_consulta = "sin_respuesta"
    # Una cuenta caída deja muchos pedidos así: un aviso por negocio y por día, no uno por pedido.
    await avisar(session, order, "sin_respuesta", clave=f"{order.tenant_id}:{datetime.now(UTC).date().isoformat()}")


def no_hay_pago(order: Any) -> None:
    """La pasarela respondió por fin que nadie pagó un pedido que estaba en revisión por falta de respuesta."""
    _poner(order, "rechazado", "La pasarela no registra ningún pago")


async def _a_revision(session: Any, order: Any, motivo: str, codigo: str, pago: str) -> None:
    if order.payment_status == "en_revision" and order.payment_status_reason == motivo:
        return  # el mismo aviso, otra vez
    _poner(order, "en_revision", motivo)
    order.pago_aplicado = pago or None
    await avisar(session, order, codigo, clave=f"{order.id}:{order.payment_status_changed_at.isoformat()}")


_AVISOS = {
    "pedido_cancelado": ("Llegó un pago de un pedido cancelado", "Revisa el pedido {n}: acepta el pago o devuelve el dinero."),
    "pedido_expirado": (
        "Llegó un pago de un pedido vencido",
        "El pedido {n} ya no tiene unidades apartadas: acepta el pago o devuelve el dinero.",
    ),
    "monto_distinto": ("Llegó un pago por otro monto", "El pago del pedido {n} no coincide con el total. Revísalo."),
    "sin_respuesta": (
        "No sabemos si pagaron un pedido",
        "La pasarela no responde por el pedido {n}, y puede haber otros. Revisa en tu cuenta si llegó el pago y decide.",
    ),
    "inventario_sin_dato": (
        "Revisa el inventario de un pedido",
        "El pedido {n} se cerró y no sabemos cuántas unidades había descontado. Ajusta el inventario a mano.",
    ),
    "devolucion_sin_dato": (
        "Revisa el inventario de una devolución",
        "Registraste una devolución del pedido {n} y no sabemos cuántas unidades habían salido. Ajusta el inventario a mano.",
    ),
    "cancelado_pagado": (
        "Cancelaste un pedido que ya estaba pagado",
        "Devuelve el dinero del pedido {n} por donde te lo pagaron y registra la devolución.",
    ),
    "comprobante_por_revisar": (
        "Revisa un comprobante de tu tienda",
        "Llegó un comprobante del pedido {n} y hay que mirarlo. Hasta que decidas, sus productos siguen apartados.",
    ),
    "comprobante_de_cerrado": (
        "Llegó un comprobante de un pedido cerrado",
        "El pedido {n} ya no tiene unidades apartadas. Mira el comprobante y decide si devuelves el dinero.",
    ),
    "transferencia_incompleta": (
        "Venció un pedido con una transferencia incompleta",
        "Por el pedido {n} transfirieron menos del total y nadie completó. Mira el comprobante y devuelve el dinero.",
    ),
    "otro_pago": (
        "Otro pago de un pedido ya pagado",
        "El pedido {n} ya estaba pagado y llegó otro pago. Revísalo en la pasarela.",
    ),
    "pago_tras_marcar": (
        "Llegó un pago en línea de un pedido que marcaste pagado",
        "Entró un pago en línea del pedido {n}. Si ya te lo habían pagado por otro medio, devuelve uno de los dos.",
    ),
    "pago_tras_devolucion": (
        "Otro pago de un pedido ya devuelto",
        "Llegó otro pago del pedido {n}, que ya tenía su devolución registrada. Revísalo en la pasarela.",
    ),
}


async def avisar(session: Any, order: Any, codigo: str, *, clave: str) -> None:
    """Centro de notificaciones (ADR-0167), en la transacción que cambia el pago. Nunca la tumba."""
    from core.notifications.service import notify
    from core.notifications.spec import NotificationSpec

    titulo, cuerpo = _AVISOS[codigo]
    oculto = getattr(order, "deleted_at", None) is not None
    if oculto:  # no se puede abrir en el panel (HU-AOS-71): el aviso no enlaza a una página que no existe
        cuerpo = "Llegó un pago del pedido {n}, que está archivado. Revísalo en la pasarela."
    log.warning("order_payment_requiere_revision", order_id=str(order.id), motivo=codigo)
    await notify(
        session,
        order.tenant_id,
        NotificationSpec(
            event_key="commerce.pago_por_revisar",
            category="ventas",
            severity="warning",
            title=titulo,
            body=cuerpo.format(n=order.public_order_number),
            dedupe_key=f"pago_por_revisar:{codigo}:{clave}",
            section="pack_commerce",
            data={"kind": "pago_por_revisar", "order_id": str(order.id)},
            target=None if oculto else {"entity": "pedido", "id": str(order.id), "section": "pack_commerce"},
        ),
    )
