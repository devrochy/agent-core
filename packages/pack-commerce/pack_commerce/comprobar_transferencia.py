"""Acción `comprobar_comprobante` (SPEC-48, HU-COM-24, ADR-0203).

Lee el comprobante de transferencia que el cliente mandó y decide con la regla D4:

1. El pedido tiene que ser del cliente de la conversación y por transferencia.
2. La imagen es la última imagen ENTRANTE de esta conversación, posterior al pedido.
3. Idempotencia: el mismo archivo (`image_sha256`) para el mismo pedido devuelve el resultado
   guardado, sin volver a llamar a la visión ni cobrar. El mismo archivo en otro pedido es
   `duplicado` (va a revisión).
4. Con la lectura activada, la visión copia los datos (`leer_comprobante`, cuota antes de llamar)
   y `evaluar_comprobante` decide; sin ella, el comprobante queda en revisión para una persona.
5. Se guarda la evidencia (`pack_commerce_payment_proofs`, la cuenta solo con 4 dígitos) y se
   actualiza `payment_status`; `pagado` encola `order.paid` en la misma transacción.
6. **Un comprobante que se pudo abrir siempre se guarda** (adenda 2026-12-29 de ADR-0203): sin cuota o
   sin visión queda `en_revision` con su motivo y la conversación pasa a una persona.
7. La misma foto o la misma referencia bancaria en otro pedido va a revisión, y también otra captura de una
   transferencia que una persona ya rechazó.

En un pedido de la tienda (ADR-0235 §10) solo valen las fotos enviadas después de vincularlo, y el plazo no vence mientras
se lee una.

Al modelo le vuelve solo el resultado y el total del servidor: nunca el texto que leyó la visión
ni las cuentas. Si solo falta dinero, cuánto falta lo escribe el servidor en `_safe_append`. Sin imagen
es un error de negocio (el agente la pide); nunca una excepción.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id

log = get_logger(__name__)

MAX_BYTES = 8 * 1024 * 1024
_MIN_REFERENCIA = 6
# En un pedido de la tienda: después no se paga más lectura ni se alarga el plazo. El comprobante se guarda igual.
_MAX_LECTURAS = 5
_PLAZO_DE_LECTURA = timedelta(minutes=10)
_SIN_LEER = {"muchas_fotos", "sin_cuota", "vision_no_disponible", "vision_no_respondio"}
_RESUMEN = {
    "pagado": "El comprobante coincide con el pedido: el pago quedó confirmado.",
    "en_revision": "El comprobante quedó en revisión: una persona del negocio lo confirma.",
    "rechazado": "El comprobante no coincide con el pedido: el pago no quedó confirmado.",
}


def _pesos(valor: Decimal) -> str:
    return "$" + f"{valor:,.0f}".replace(",", ".")


def _cuanto_falta(match: dict[str, Any], total: Decimal) -> str:
    """El bloque que lee el cliente cuando su transferencia fue por menos, o `""` si el problema es otro."""
    if "leido" not in match:
        return ""
    leido = Decimal(str(match["leido"]))
    if leido >= total:
        return ""
    return (
        f"En tu comprobante leímos {_pesos(leido)} y el total es {_pesos(total)}: faltan {_pesos(total - leido)}. "
        "Puedes transferir lo que falta y mandar ese comprobante. Si el valor no es el que enviaste, avísanos y lo revisa "
        "una persona."
    )


def _salida(order: Any, status: str, *, repetido: bool = False, match: dict[str, Any] | None = None) -> dict[str, Any]:
    from .pagos_pedido import CERRADOS

    salida: dict[str, Any] = {
        "order_id": str(order.id),
        "public_order_number": order.public_order_number,
        "resultado": status,
        "total": float(Decimal(str(order.total))),
        "detalle": _RESUMEN[status],
        # El dato que cierra la tarea solo existe si el servidor lo confirmó.
        "comprobante": "recibido",
    }
    if status == "pagado":
        salida["pago_confirmado"] = "confirmado"
    if status != "pagado":
        salida["hint"] = (
            "Dile al cliente que una persona revisa su comprobante y le confirma."
            if status == "en_revision"
            else "Dile que el comprobante no coincide con el pedido y ofrécele hablar con una persona."
        ) + (
            " Si después manda otra foto o dice que la mandó de nuevo, vuelve a llamar comprobar_comprobante:"
            " nunca le digas que no hace falta revisarla."
        )
    pendiente = order.payment_status == "rechazado" and order.status not in CERRADOS
    if order.origin == "tienda":  # sin tiempo para completar no se le pide más dinero
        from pack_commerce.estados_pedido import por_transferir

        pendiente = pendiente and por_transferir(order, datetime.now(UTC) + _PLAZO_DE_LECTURA)
    if status == "rechazado" and pendiente and (falta := _cuanto_falta(match or {}, Decimal(str(order.total)))):
        salida["_safe_append"] = falta
        salida["detalle"] = "El comprobante es por menos del total."
        salida["hint"] = (
            "El sistema le escribe al cliente cuánto falta: no digas cifras. Pídele completar el pago y mandar la foto. "
            "Cuando la mande, vuelve a llamar comprobar_comprobante."
        )
    if repetido:
        salida["repetido"] = True
        salida["detalle"] = "Es la misma foto que ya se revisó: " + salida["detalle"][0].lower() + salida["detalle"][1:]
    return salida


async def _ultima_imagen(session: Any, tenant_id: uuid.UUID, conversation_id: Any, desde: Any) -> Any:
    from core.db.models import Message

    return (
        await session.execute(
            select(Message)
            .where(
                Message.tenant_id == tenant_id,
                Message.conversation_id == conversation_id,
                Message.direction == "inbound",
                Message.media_type.like("image/%"),
                Message.media_url.is_not(None),
                Message.created_at >= desde,
            )
            .order_by(Message.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _leer_archivo(key: str) -> bytes | None:
    """El archivo, solo si está en la carpeta de medios de ESTE negocio (una key ajena o hostil,
    de un dato viejo o de otro canal, no se abre)."""
    from core import almacenamiento
    from core.shared.tenant import current_tenant_slug

    slug = await current_tenant_slug()
    if not slug or not almacenamiento.key_limpia(key):
        return None
    ruta = almacenamiento.abrir(key, dentro_de=almacenamiento.carpeta_de("media", slug))
    if ruta is None or not ruta.is_file() or ruta.stat().st_size > MAX_BYTES:
        return None
    return ruta.read_bytes()


def _a_una_persona(order: Any) -> dict[str, Any]:
    """No es un error: el comprobante quedó recibido. El loop escala y avisa al equipo."""
    return {"escalate": True, "detail": f"Comprobante del pedido {order.public_order_number} sin leer: revisa el pago."}


async def _falta_avisar(session: Any, order: Any, comprobante: Any, conversation_id: Any) -> bool:
    """El comprobante sin leer quedó guardado, pero el turno se cortó antes de pasar la conversación a una persona."""
    from core.db.models import Escalation

    sin_leer = _SIN_LEER & set((comprobante.match or {}).get("motivos") or [])
    if not sin_leer or comprobante.reviewed_at is not None or order.payment_status != "en_revision":
        return False
    aviso = await session.execute(
        select(Escalation.id)
        .where(
            Escalation.tenant_id == order.tenant_id,
            Escalation.conversation_id == conversation_id,
            Escalation.created_at >= comprobante.created_at,
        )
        .limit(1)
    )
    return aviso.first() is None


def _referencia(texto: Any) -> str:
    """La referencia para comparar. Corta no identifica una transferencia: vale como si no estuviera."""
    limpia = re.sub(r"[^a-z0-9]", "", str(texto or "").lower())
    return limpia if len(limpia) >= _MIN_REFERENCIA else ""


async def _ya_se_uso(session: Any, tenant_id: uuid.UUID, order_id: uuid.UUID, sha: str, referencia: str) -> bool:
    """¿Esa foto o esa transferencia ya se presentó para otro pedido del negocio? Con candado hasta el final de la
    transacción: dos pedidos a la vez no pasan. Siempre primero la foto y después la referencia."""
    for clave in (f"foto:{tenant_id}:{sha}", f"referencia:{tenant_id}:{referencia}" if referencia else ""):
        if clave:
            await session.execute(
                text("select pg_advisory_xact_lock(hashtextextended(cast(:c as text), 0))"), {"c": f"comprobante:{clave}"}
            )
    fila = await session.execute(
        text(
            "select 1 from pack_commerce_payment_proofs where tenant_id = :t and order_id <> :o and deleted_at is null "
            "and (image_sha256 = :s or (:r <> '' "
            "and regexp_replace(lower(extracted->>'referencia'), '[^a-z0-9]', '', 'g') = :r)) limit 1"
        ),
        {"t": tenant_id, "o": order_id, "s": sha, "r": referencia},
    )
    return fila.first() is not None


def _puede_ser_la_misma(comprobante: Any, referencia: str) -> bool:
    otra = _referencia((comprobante.extracted or {}).get("referencia"))
    return not otra or not referencia or otra == referencia


def _en_duda(otros: list[Any], referencia: str) -> bool:
    """Otra captura de una transferencia que ya se usó, o que una persona rechazó, no se da por buena sola."""
    return any(
        _puede_ser_la_misma(p, referencia)
        and p.status != "pagado"
        and (p.reviewed_at is not None or "duplicado" in (p.match or {}).get("motivos", []))
        for p in otros
    )


def _por_que_no_pedir_mas(order: Any, otros: list[Any], referencia: str) -> str | None:
    """Por qué no se le pide al cliente transferir lo que falta: ese dinero lo mira una persona."""
    from .pagos_pedido import CERRADOS

    if order.status in CERRADOS:
        return "pedido_no_abierto"
    # Las partes no se suman solas. Otra captura de la misma transferencia no es otra parte.
    otra_parte = any(
        _transferencia_incompleta(p.match or {})
        and not (referencia and _referencia((p.extracted or {}).get("referencia")) == referencia)
        for p in otros
    )
    return "pago_en_partes" if otra_parte or order.payment_status == "en_revision" else None


def _transferencia_incompleta(match: dict[str, Any]) -> bool:
    """Llegó plata a la cuenta del negocio, pero menos que el total."""
    motivos = match.get("motivos") or []
    return (
        "monto_menor" in motivos
        and bool((match.get("coincidencias") or {}).get("cuenta"))
        and not {"transferencia_fallida", "duplicado"} & set(motivos)
    )


async def _se_puede_leer(tenant_id: uuid.UUID, order_id: uuid.UUID) -> bool:
    """Antes de leer una foto nueva de un pedido de la tienda: que no venza mientras se lee, y no más de unas pocas
    lecturas por pedido. En su propia transacción: el cron tiene que ver el plazo nuevo durante la lectura."""
    from core.db.session import get_session
    from pack_commerce.estados_pedido import por_transferir
    from pack_commerce.models import PaymentProof
    from pack_commerce.vivos import pedido_vivo

    async with get_session() as session:
        order = await pedido_vivo(session, order_id, tenant_id, bloquear=True)
        if order is None or order.origin != "tienda":
            return True
        fotos = await session.execute(
            select(func.count()).where(
                PaymentProof.tenant_id == tenant_id, PaymentProof.order_id == order_id, PaymentProof.deleted_at.is_(None)
            )
        )
        if fotos.scalar_one() >= _MAX_LECTURAS:
            return False
        ahora = datetime.now(UTC)
        if por_transferir(order, ahora):
            order.expires_at = max(order.expires_at, ahora + _PLAZO_DE_LECTURA)
        return True


async def comprobar(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
    from core.db.session import get_session
    from pack_commerce.comprobantes import (
        ComprobanteNoLeido,
        ComprobanteTransferencia,
        PedidoAComparar,
        evaluar_comprobante,
        extraido_para_guardar,
        leer_comprobante,
    )
    from pack_commerce.formas_de_pago import config_del_agente
    from pack_commerce.models import Order, PaymentProof
    from pack_commerce.pagos_pedido import CERRADOS, COMPROBANTE, aplicar_pago, avisar, monto_cuadra

    tenant_id = get_current_tenant_id()
    try:
        order_uuid = uuid.UUID(str(arguments.get("order_id") or ""))
    except ValueError:
        return {"error": "pedido_no_encontrado", "detail": "Pedido no encontrado."}
    nota = str(arguments.get("nota") or "").strip()[:300] or None

    async with get_session() as session:
        order = (
            await session.execute(
                select(Order).where(
                    Order.tenant_id == tenant_id,
                    Order.id == order_uuid,
                    Order.customer_id == context.customer_id,
                    Order.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if order is None:
            return {"error": "pedido_no_encontrado", "detail": "Pedido no encontrado."}
        if order.origin == "tienda" and order.linked_at is None:
            return {"error": "pedido_no_encontrado", "detail": "Pedido no encontrado."}
        if order.payment_method != "transferencia":
            return {"error": "no_es_transferencia", "detail": "Ese pedido no se paga por transferencia."}
        if order.payment_status == "pagado":
            return _salida(order, "pagado", repetido=True)
        if order.payment_status == "devuelto":
            from pack_commerce.skills import _PAGO_SIN_COBRO

            return dict(_PAGO_SIN_COBRO["devuelto"])
        mensaje = await _ultima_imagen(session, tenant_id, context.conversation_id, order.linked_at or order.created_at)
        if mensaje is None:
            return {
                "error": "sin_comprobante",
                "detail": "Todavía no hay una foto del comprobante en esta conversación.",
                "hint": "Pídele al cliente la foto o captura del comprobante de la transferencia.",
            }
        image_key, message_id, mime = str(mensaje.media_url), mensaje.id, str(mensaje.media_type)
        creado, total = order.created_at, Decimal(str(order.total))

    contenido = await _leer_archivo(image_key)
    if contenido is None:
        return {
            "error": "sin_comprobante",
            "detail": "No pudimos abrir la foto del comprobante.",
            "hint": "Pídele al cliente que la mande de nuevo.",
        }
    sha = hashlib.sha256(contenido).hexdigest()

    async with get_session() as session:
        previos = (
            await session.execute(
                select(PaymentProof).where(
                    PaymentProof.tenant_id == tenant_id,
                    PaymentProof.image_sha256 == sha,
                    PaymentProof.deleted_at.is_(None),
                )
            )
        ).scalars().all()
    mismo = next((p for p in previos if p.order_id == order_uuid), None)
    if mismo is not None:
        async with get_session() as session:
            order = (
                await session.execute(
                    select(Order).where(
                        Order.tenant_id == tenant_id, Order.id == order_uuid, Order.deleted_at.is_(None)
                    )
                )
            ).scalar_one_or_none()
            if order is None:  # se ocultó entre la validación y aquí (HU-AOS-71)
                return {"error": "pedido_no_encontrado", "detail": "Pedido no encontrado."}
            # Manda el pedido: después de esta foto una persona pudo decidir otra cosa sobre el pago.
            decidido = mismo.status != "rechazado" and order.payment_status in _RESUMEN
            salida = _salida(order, order.payment_status if decidido else mismo.status, repetido=True, match=mismo.match)
            if await _falta_avisar(session, order, mismo, context.conversation_id):
                salida |= _a_una_persona(order)
            return salida
    duplicado = bool(previos)

    config = await config_del_agente(context.agent_id)
    from .formas_de_pago import cuentas_del_agente, leer_comprobante_del_agente

    cuentas = await cuentas_del_agente(context.agent_id)  # los tipos de transferencia del negocio (ADR-0220)
    referencia, sin_leer = "", False
    if await leer_comprobante_del_agente(context.agent_id):
        try:
            if not await _se_puede_leer(tenant_id, order_uuid):
                raise ComprobanteNoLeido("muchas_fotos")
            extraido = await leer_comprobante(
                tenant_id,
                contenido,
                mime,
                resultado_ledger={"order_id": str(order_uuid), "image_sha256": sha},
                moneda=str(getattr(config, "currency_code", None) or "COP"),
            )
            # El comprobante trae la hora local del banco, sin zona: el pedido se compara en la zona
            # del negocio (con UTC, un pago de minutos después parecía anterior al pedido).
            from core.shared.tiempo_negocio import zona_del_negocio

            creado_local = creado.astimezone(await zona_del_negocio(tenant_id)) if creado.tzinfo else creado
            evaluacion = evaluar_comprobante(
                extraido, PedidoAComparar(total=total, creado=creado_local), cuentas, duplicado=duplicado
            )
            guardado, match = extraido_para_guardar(extraido), evaluacion.como_json()
            status, referencia = evaluacion.status, _referencia(extraido.referencia)
            if evaluacion.solo_falta_dinero:
                match["leido"] = str(extraido.monto)
        except ComprobanteNoLeido as exc:
            # Sin leerlo no se cobró nada, pero el cliente ya pagó: se guarda y lo mira una persona.
            sin_leer = exc.motivo != "ilegible"
            if sin_leer:
                log.warning("comprobante_no_leido", motivo=exc.motivo, order_id=str(order_uuid))
            vacio = ComprobanteTransferencia()
            guardado, match, status = extraido_para_guardar(vacio), {"resultado": "en_revision", "motivos": [exc.motivo]}, "en_revision"
    else:
        guardado, match, status = {}, {"resultado": "en_revision", "motivos": ["lectura_apagada"]}, "en_revision"
    if nota:
        match["nota_del_cliente"] = nota

    from core.db.models import Message

    async with get_session() as session:
        order = (
            await session.execute(
                select(Order)
                .where(Order.tenant_id == tenant_id, Order.id == order_uuid, Order.deleted_at.is_(None))
                .with_for_update()
            )
        ).scalar_one_or_none()
        foto_viva = message_id is None or (
            await session.execute(
                select(Message.id).where(
                    Message.id == message_id, Message.tenant_id == tenant_id, Message.media_url == image_key
                )
            )
        ).first() is not None
        # Se ocultó entre la validación y aquí (HU-AOS-71), o suprimieron a la persona mientras se leía su foto.
        if order is None or order.customer_id != context.customer_id or not foto_viva:
            return {"error": "pedido_no_encontrado", "detail": "Pedido no encontrado."}
        if status == "pagado" and not monto_cuadra(total, order.total):
            # El pedido cambió mientras se leía la foto: el comprobante cuadraba con el total anterior.
            status = "en_revision"
            motivo = "monto_menor" if total < Decimal(str(order.total)) else "monto_mayor"
            match = {**match, "resultado": status, "motivos": [*(match.get("motivos") or []), motivo]}
        otros = [
            p
            for p in (
                await session.execute(
                    select(PaymentProof).where(
                        PaymentProof.tenant_id == tenant_id,
                        PaymentProof.order_id == order_uuid,
                        PaymentProof.deleted_at.is_(None),
                    )
                )
            ).scalars()
            if p.image_sha256 != sha
        ]
        motivos = list(match["motivos"])
        if await _ya_se_uso(session, tenant_id, order_uuid, sha, referencia) and "duplicado" not in motivos:
            motivos.append("duplicado")
            if "coincidencias" in match:
                match["coincidencias"] = {**match["coincidencias"], "no_duplicado": False}
            status = "en_revision" if status == "pagado" else status
        if status == "pagado" and _en_duda(otros, referencia):
            motivos.append("otro_comprobante_en_duda")
            status = "en_revision"
        if status == "rechazado" and _transferencia_incompleta({**match, "motivos": motivos}):
            if por_que := _por_que_no_pedir_mas(order, otros, referencia):
                motivos.append(por_que)
                status = "en_revision"
        match = {**match, "resultado": status, "motivos": motivos}
        if motivos != ["monto_menor"]:
            match.pop("leido", None)
        comprobante = PaymentProof(
            tenant_id=tenant_id,
            order_id=order_uuid,
            conversation_id=context.conversation_id,
            message_id=message_id,
            image_key=image_key,
            image_sha256=sha,
            extracted=guardado,
            match=match,
            status=status,
        )
        try:
            async with session.begin_nested():
                session.add(comprobante)
        except IntegrityError:
            # Otra llamada guardó el mismo comprobante a la vez: vale el que quedó.
            previo = (
                await session.execute(
                    select(PaymentProof).where(
                        PaymentProof.tenant_id == tenant_id,
                        PaymentProof.order_id == order_uuid,
                        PaymentProof.image_sha256 == sha,
                        PaymentProof.deleted_at.is_(None),
                    )
                )
            ).scalar_one()
            return _salida(order, previo.status, repetido=True, match=previo.match)
        antes = order.payment_status
        quedo = await aplicar_pago(
            session,
            order,
            "aprobado" if status == "pagado" else status,
            pago=f"{COMPROBANTE}{sha}",
            da_plazo=motivos == ["monto_menor"],
        )
        # El que coincide con un pedido cerrado ya lo avisó `aplicar_pago`.
        if order.origin == "tienda" and quedo == "en_revision" != antes and not sin_leer and status != "pagado":
            codigo = "comprobante_de_cerrado" if order.status in CERRADOS else "comprobante_por_revisar"
            await avisar(session, order, codigo, clave=f"{order.id}:{order.payment_status_changed_at.isoformat()}")
        if status == "pagado" and quedo != "pagado":
            # El comprobante coincide, pero el pedido ya no está abierto: lo decide una persona (ADR-0235 §7).
            status = "en_revision"
            match = {**match, "resultado": status, "motivos": [*(match.get("motivos") or []), "pedido_no_abierto"]}
            comprobante.status, comprobante.match = status, match
        log.info("comprobante_evaluado", order_id=str(order_uuid), resultado=status, duplicado=duplicado)
        salida = _salida(order, status, match=match)
        if sin_leer and quedo == "en_revision":
            salida |= _a_una_persona(order)
        return salida
