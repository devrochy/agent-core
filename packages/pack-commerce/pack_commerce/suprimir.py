"""Supresión de los datos de una persona en Comercio (ADR-0164, ADR-0235 §5).

De sus pedidos cerrados se borran nombre, documento, dirección y contacto, y su token deja de abrir. Quedan número, renglones
y montos, que son la contabilidad del negocio. Un pedido en curso o con un pago por revisar se conserva: sin esos datos no se puede entregar ni devolver.
Si otra persona pagó por WhatsApp un pedido de la tienda, suprimirla lo desvincula y los datos de quien compró se quedan.
En los dos casos se borran los comprobantes con su foto; de cada uno queda lo que impide usarlo otra vez.
Repetirlo no cambia nada; al cerrarse el pedido se vuelve a pedir.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, exists, func, or_, select, text, update

from core.db.models import Customer
from core.db.session import get_session
from core.mcp.types import ResumenSupresion
from core.shared.logger import get_logger
from pack_commerce.models import Order, PaymentProof

log = get_logger(__name__)

# Quien compró y nunca se confirmó no sale en Clientes: nadie en el negocio puede atender su solicitud de borrado.
DIAS_PROVISIONAL = 15
_LOTE = 200
EN_CURSO = ("abierto", "despachado")
MOTIVO_EN_CURSO = (
    "Pedidos en curso o con un pago por revisar: sin sus datos no se pueden entregar ni devolver. Repite la supresión al cerrarlos."
)
MOTIVO_COMPRADOR = "También compró en la tienda con su número: esos datos se borran al suprimir a esa persona como comprador."
_QUEDA_DE_LO_LEIDO = ("referencia", "monto", "moneda", "fecha")
_QUEDA_DE_LA_DECISION = ("resultado", "motivos", "coincidencias", "leido")


async def suprimir_titular(tenant_id: uuid.UUID, customer_id: uuid.UUID) -> ResumenSupresion:
    compro = or_(
        Order.buyer_customer_id == customer_id, and_(Order.buyer_customer_id.is_(None), Order.customer_id == customer_id)
    )
    suyos = (Order.tenant_id == tenant_id, compro)
    pago_por_otro = (
        Order.tenant_id == tenant_id,
        Order.customer_id == customer_id,
        Order.buyer_customer_id.is_not(None),
        Order.buyer_customer_id != customer_id,
    )
    de_ambos = (Order.tenant_id == tenant_id, or_(compro, Order.customer_id == customer_id))
    en_curso = or_(Order.status.in_(EN_CURSO), Order.payment_status == "en_revision")
    async with get_session() as session:
        # Bloqueados hasta confirmar: nadie los reabre mientras se borran sus fotos.
        cerrados = (
            await session.execute(select(Order.id).where(*de_ambos, ~en_curso).order_by(Order.id).with_for_update())
        ).scalars().all()
        comprobantes, sin_borrar = await _limpiar_comprobantes(session, tenant_id, list(cerrados))
        es_quien_compro = await _compro_con_su_numero(session, tenant_id, customer_id, pago_por_otro)
        # Los que tienen una foto sin borrar siguen unidos: así el reintento los encuentra.
        desvinculados = await session.execute(
            update(Order)
            .where(*pago_por_otro, Order.id.in_(cerrados), Order.id.not_in(sin_borrar))
            .values(customer_id=Order.buyer_customer_id, conversation_id=None, link_code_hash=None, linked_at=None)
        )
        hechos = await session.execute(
            update(Order)
            .where(*suyos, Order.id.in_(cerrados))
            .values(
                delivery_full_name=None,
                delivery_id_document=None,
                delivery_address=None,
                delivery_municipality=None,
                delivery_city=None,
                buyer_phone=None,
                buyer_email=None,
                public_token_hash=None,
                link_code_hash=None,
            )
        )
        # `custom` no está en el modelo: ahí queda la huella de la IP desde la que compró.
        await session.execute(
            text(
                "update pack_commerce_orders set custom = custom - 'origen' where tenant_id = :t "
                "and (buyer_customer_id = :c or buyer_customer_id is null and customer_id = :c) and id = any(:ids) and custom ? 'origen'"
            ),
            {"t": tenant_id, "c": customer_id, "ids": list(cerrados)},
        )
        quedan = (await session.execute(select(func.count()).where(*de_ambos, en_curso))).scalar_one()
    if sin_borrar:  # lo demás ya quedó hecho; quien llama lo anota como fallido y lo repite
        raise RuntimeError(f"comprobantes sin borrar en {len(sin_borrar)} pedidos")
    pedidos = hechos.rowcount + desvinculados.rowcount
    tablas = {Order.__tablename__: pedidos, PaymentProof.__tablename__: comprobantes}
    motivos = [m for m, aplica in ((MOTIVO_EN_CURSO, quedan), (MOTIVO_COMPRADOR, es_quien_compro)) if aplica]
    return ResumenSupresion(
        tablas={tabla: cuantas for tabla, cuantas in tablas.items() if cuantas},
        conservado={Order.__tablename__: " ".join(motivos)} if motivos else {},
    )


async def _compro_con_su_numero(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID, pago_por_otro: Any) -> bool:
    """Pagó por WhatsApp una compra hecha con su mismo teléfono: es la misma persona en dos fichas."""
    from core.shared.telefono import telefono_de_whatsapp

    externo = (
        await session.execute(select(Customer.external_id).where(Customer.id == customer_id, Customer.tenant_id == tenant_id))
    ).scalar_one_or_none()
    telefono = telefono_de_whatsapp(externo) if externo else None
    if telefono is None:
        return False
    return (await session.execute(select(Order.id).where(*pago_por_otro, Order.buyer_phone == telefono).limit(1))).first() is not None


async def _limpiar_comprobantes(session: Any, tenant_id: uuid.UUID, pedidos: list[uuid.UUID]) -> tuple[int, list[uuid.UUID]]:
    """Borra cada foto y lo que identifica a alguien. Quedan la huella del archivo, la referencia y la decisión, que impiden
    usarla otra vez, y el monto y la fecha: el negocio puede tener esa plata sin resolver. Devuelve cuántos limpió y los
    pedidos con una foto que no se pudo borrar, que se quedan como estaban."""
    from core import almacenamiento
    from core.db.models import Message
    from core.shared.tenant import current_tenant_slug

    filas = (
        await session.execute(
            select(PaymentProof).where(
                PaymentProof.tenant_id == tenant_id, PaymentProof.order_id.in_(pedidos), PaymentProof.image_key != ""
            )
        )
    ).scalars().all()
    if not filas:
        return 0, []
    slug = await current_tenant_slug()
    carpeta = almacenamiento.carpeta_de("media", slug) if slug else None
    limpios, sin_borrar = 0, set()
    for fila in filas:
        mensajes = await _mensajes_con_esa_foto(session, tenant_id, fila, carpeta)
        en_uso = (
            await session.execute(
                select(PaymentProof.id)
                .where(
                    PaymentProof.tenant_id == tenant_id,
                    PaymentProof.image_key == fila.image_key,
                    PaymentProof.order_id.not_in(pedidos),
                )
                .limit(1)
            )
        ).first()
        if en_uso is None:
            try:
                if carpeta is None:
                    raise OSError("el negocio no tiene carpeta de archivos")
                for clave in {fila.image_key, *(m.media_url for m in mensajes)}:
                    almacenamiento.borrar(clave, dentro_de=carpeta)
            except OSError as exc:
                log.warning("comprobante_sin_borrar", order_id=str(fila.order_id), error=type(exc).__name__)
                sin_borrar.add(fila.order_id)
                continue
            if mensajes:  # la descripción automática de la foto puede traer el nombre y el banco
                await session.execute(
                    update(Message)
                    .where(Message.tenant_id == tenant_id, Message.id.in_([m.id for m in mensajes]))
                    .values(media_url=None, media_transcription=None)
                )
        fila.extracted = {k: v for k, v in (fila.extracted or {}).items() if k in _QUEDA_DE_LO_LEIDO}
        fila.match = {k: v for k, v in (fila.match or {}).items() if k in _QUEDA_DE_LA_DECISION}
        fila.image_key, fila.message_id, fila.conversation_id, fila.review_note = "", None, None, None
        limpios += 1
    await session.flush()
    return limpios, sorted(sin_borrar)


async def _mensajes_con_esa_foto(session: Any, tenant_id: uuid.UUID, fila: Any, carpeta: str | None) -> list[Any]:
    """El mensaje del comprobante y los de la misma conversación que repiten la foto: cada envío guarda su propio archivo."""
    from core import almacenamiento
    from core.db.models import Message

    if fila.conversation_id is None:
        return []
    candidatos = (
        await session.execute(
            select(Message.id, Message.media_url).where(
                Message.tenant_id == tenant_id,
                Message.conversation_id == fila.conversation_id,
                Message.direction == "inbound",
                Message.media_type.like("image/%"),
                Message.media_url.is_not(None),
            )
        )
    ).all()
    iguales = []
    for m in candidatos:
        ruta = almacenamiento.abrir(m.media_url, dentro_de=carpeta) if carpeta else None
        if m.id == fila.message_id or m.media_url == fila.image_key:
            iguales.append(m)
        elif ruta is not None and hashlib.sha256(ruta.read_bytes()).hexdigest() == fila.image_sha256:
            iguales.append(m)
    return iguales


async def olvidar_provisionales(tenant_id: uuid.UUID, *, ahora: datetime) -> int:
    """Suprime a los compradores de la tienda que no llegaron a ser clientes. Se queda el pedido, sin sus datos. No toca a
    quien tenga un pedido en curso o un pago por revisar. Corre dentro del `tenant_scope` del negocio."""
    from core.memory.supresion import suprimir_titular_del_negocio

    pendiente = exists().where(
        Order.tenant_id == tenant_id,
        Order.buyer_customer_id == Customer.id,
        or_(Order.status.in_(EN_CURSO), Order.payment_status.in_(("en_revision", "pagado"))),
    )
    quien = (
        Customer.tenant_id == tenant_id,
        Customer.provisional.is_(True),
        Customer.deleted_at.is_(None),
        Customer.created_at < ahora - timedelta(days=DIAS_PROVISIONAL),
        ~pendiente,
    )
    async with get_session() as session:
        ids = (await session.execute(select(Customer.id).where(*quien).order_by(Customer.created_at).limit(_LOTE))).scalars().all()
    hechos = 0
    for customer_id in ids:
        async with get_session() as session:  # entre tanto pudieron reabrir y confirmar su pedido
            if (await session.execute(select(Customer.id).where(Customer.id == customer_id, *quien))).first() is None:
                continue
        informe = await suprimir_titular_del_negocio(tenant_id, customer_id, actor="system:tienda")
        if informe["fallidos"]:
            continue  # sigue en la lista: se reintenta mañana
        async with get_session() as session:
            await session.execute(
                update(Customer).where(Customer.id == customer_id, *quien).values(name=None, deleted_at=ahora)
            )
        hechos += 1
    return hechos
