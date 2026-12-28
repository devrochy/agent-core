"""Entrega proactiva de la factura por el mismo chat (ADR-0221 §15, HU-FAC-04).

El cron `pack_invoicing.entregar` toma las facturas `emitida` con entrega `pendiente` o `reintentar` y manda al cliente un
enlace firmado de vida corta por la conversación de la venta (`send_to_conversation`). No hay adjunto: el canal no tiene
`send_document`. La entrega nunca toca la emisión: si falla, `emitida` queda como está y el dueño recibe un aviso.

Estados de `delivery_state`:
- `pendiente`: aún no se intentó. `reintentar`: se intentó y falló por algo pasajero, o el negocio, el cliente o la conexión
  están en pausa (la pausa NO cuenta como intento). `entregada`: el mensaje quedó encolado en el canal. `fallida`: no se va
  a reintentar (ventana de 24 h vencida, conversación inexistente o cerrada, tope de intentos o 7 días sin entregarse).
  `en_pagina`: venta de la tienda sin conversación; el comprador la descarga desde la página de su pedido (ADR-0235 §11).

`entregada` significa «encolada»: el envío real es asíncrono. Por eso `reconciliar` mira durante 24 horas si la burbuja
quedó `failed` y, si es así, vuelve a `reintentar` en lugar de dejar al cliente sin su documento mientras el sistema dice
que se entregó.

Idempotencia: cada intento usa el prefijo `invoicing:entrega:<id>:<n>`. Antes de enviar se busca un mensaje no fallido con
cualquier prefijo de esa factura (un cron que murió tras encolar no reenvía). Un `failed` con id propio no choca con el
siguiente intento porque `n` sube.

El enlace se firma en cada intento: uno viejo puede haber vencido. Nunca se loguea el texto del mensaje ni el enlace.
"""

from __future__ import annotations

import re
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import or_, select, update

from core.db.models import Conversation, Customer, Message, Tenant
from core.db.session import get_session
from core.shared.exceptions import OutboundWindowExpiredError
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id, tenant_scope
from core.tasks.cron_negocio import debe_correr, registrar, registrar_fallo
from pack_invoicing import archivos, avisos
from pack_invoicing import emisor as emisor_
from pack_invoicing.documento import COMPROBANTE_INTERNO, SIMULADO, limpio
from pack_invoicing.estados import EMITIDA
from pack_invoicing.models import Factura, utcnow

log = get_logger(__name__)

CRON = "pack_invoicing.entregar"
PREFIJO = "invoicing:entrega"
MAX_ENTREGAS = 6
LOTE = 20
BLOQUEO = timedelta(minutes=5)
PAUSA_ESPERA = timedelta(minutes=30)
VIDA_MAXIMA = timedelta(days=7)
VENTANA_RECONCILIAR = timedelta(
    hours=24
)  # lo que vive el enlace: el sweeper del canal puede marcar `failed` horas después
ESPERA_BASE_MIN = 5
ESPERA_MAXIMA_MIN = 360

_MARCADORES = re.compile(r"\{(?:documento|numero|enlace)\}")
MENSAJE_POR_DEFECTO = "Aquí tienes tu {documento} {numero}: {enlace}\nEl enlace vence en 24 horas."

PENDIENTE, REINTENTAR, ENTREGADA, FALLIDA = "pendiente", "reintentar", "entregada", "fallida"
EN_PAGINA = "en_pagina"  # terminal: se descarga desde la página del pedido
CANAL_TIENDA = "tienda"
POR_ENTREGAR = (PENDIENTE, REINTENTAR)

# Códigos de `delivery_error` (vocabulario cerrado: nunca texto del canal ni del cliente).
SIN_CONVERSACION = "sin_conversacion"
CONVERSACION_INEXISTENTE = "conversacion_inexistente"
CONVERSACION_CERRADA = "conversacion_cerrada"
VENTANA_VENCIDA = "ventana_vencida"
ENVIO_NO_ENCOLADO = "envio_no_encolado"
ENVIO_FALLO = "envio_fallo"
ENVIO_FALLIDO = "envio_fallido"
SIN_ARCHIVO = "sin_archivo"
CADUCADA = "caducada"


def _filas(resultado: Any) -> int:
    return int(getattr(resultado, "rowcount", 0) or 0)


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("facturación: usar dentro de tenant_scope()")
    return tenant_id


def _espera(intentos: int) -> timedelta:
    return timedelta(minutes=min(ESPERA_BASE_MIN * 2 ** max(intentos - 1, 0), ESPERA_MAXIMA_MIN))


# ───────────────────────────── el mensaje ─────────────────────────────


def _palabra(document_type: str | None) -> str:
    """«Comprobante» nunca se llama «factura electrónica» (un comprobante interno no lo es)."""
    if document_type == COMPROBANTE_INTERNO:
        return "comprobante"
    if document_type == SIMULADO:
        return "documento de prueba"
    return "factura"


def _numero(fila: Factura) -> str:
    return limpio(fila.provider_number or f"{fila.prefix or ''}{fila.number or ''}")


def armar_mensaje(plantilla: str | None, fila: Factura, enlace: str) -> str:
    """Rellena `{documento}`, `{numero}` y `{enlace}` por sustitución de texto (no `str.format`: la plantilla la escribe el
    dueño y una llave suelta o `{0.__class__}` no debe romper ni leer nada). Sin `{enlace}` el enlace se añade al final:
    el mensaje nunca sale sin el documento."""
    if plantilla and plantilla.strip():
        # `limpio` quita también los saltos de línea: se limpia línea por línea para conservar los del dueño.
        texto = "\n".join(limpio(linea) for linea in plantilla.splitlines())
    else:
        texto = MENSAJE_POR_DEFECTO
    if "{enlace}" not in texto:
        texto = f"{texto}\n{{enlace}}"
    valores = {
        "{documento}": _palabra(fila.document_type),
        "{numero}": _numero(fila),
        "{enlace}": enlace,
    }
    # Una sola pasada: un valor que contenga otro marcador (un número con «{enlace}») no se vuelve a sustituir.
    return _MARCADORES.sub(lambda m: valores[m.group(0)], texto)


# ───────────────────────────── cola ─────────────────────────────


async def reclamar() -> list[uuid.UUID]:
    """Toma UNA factura lista: fija el candado de entrega. De a una, para que el candado no venza esperando su turno."""
    tenant_id = _tenant()
    ahora = utcnow()
    listas = [
        Factura.tenant_id == tenant_id,
        Factura.status == EMITIDA,
        Factura.delivery_state.in_(POR_ENTREGAR),
        or_(Factura.delivery_next_at.is_(None), Factura.delivery_next_at <= ahora),
        or_(Factura.delivery_locked_until.is_(None), Factura.delivery_locked_until < ahora),
    ]
    async with get_session() as session:
        elegidas = (
            (
                await session.execute(
                    select(Factura.id)
                    .where(*listas)
                    .order_by(Factura.updated_at)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        if not elegidas:
            return []
        filas = await session.execute(
            update(Factura)
            .where(Factura.id.in_(elegidas), *listas)
            .values(delivery_locked_until=ahora + BLOQUEO)
            .returning(Factura.id)
        )
        return [r[0] for r in filas.all()]


async def _cerrar(fila: Factura, *, estado: str, error: str | None, **valores: Any) -> bool:
    """Cambio de estado condicional: solo si la fila sigue siendo la que se reclamó (mismos intentos y estado)."""
    async with get_session() as session:
        resultado = await session.execute(
            update(Factura)
            .where(
                Factura.id == fila.id,
                Factura.tenant_id == _tenant(),
                Factura.status == EMITIDA,
                Factura.delivery_state.in_(POR_ENTREGAR),
                Factura.delivery_attempts == fila.delivery_attempts,
            )
            .values(
                delivery_state=estado,
                delivery_error=error,
                delivery_locked_until=None,
                updated_at=utcnow(),
                **valores,
            )
        )
    return _filas(resultado) == 1


async def _terminal(fila: Factura, codigo: str) -> None:
    """No se va a reintentar: `fallida`, con el código y un aviso (en F1 fuera de las 24 h solo queda el aviso)."""
    if await _cerrar(fila, estado=FALLIDA, error=codigo, delivery_next_at=None):
        await avisos.avisar(_tenant(), "entrega_fallida", fila.id, fila.order_id)


async def _fallo(fila: Factura, codigo: str) -> None:
    """Un intento real que no salió: cuenta, espera creciente y, al tope, `fallida`."""
    intentos = fila.delivery_attempts + 1
    if intentos >= MAX_ENTREGAS:
        if await _cerrar(
            fila, estado=FALLIDA, error=codigo, delivery_attempts=intentos, delivery_next_at=None
        ):
            await avisos.avisar(_tenant(), "entrega_fallida", fila.id, fila.order_id)
        return
    await _cerrar(
        fila,
        estado=REINTENTAR,
        error=codigo,
        delivery_attempts=intentos,
        delivery_next_at=utcnow() + _espera(intentos),
    )


async def _posponer(fila: Factura, motivo: str) -> None:
    """Pausa del negocio, del cliente o de la conexión: no es un intento ni un fallo, se espera."""
    await _cerrar(fila, estado=REINTENTAR, error=motivo, delivery_next_at=utcnow() + PAUSA_ESPERA)


async def _ya_encolado(invoice_id: uuid.UUID) -> int | None:
    """Número de intento del mensaje NO fallido de esta factura, si lo hay. Si el cron murió tras encolar, no se manda otro."""
    async with get_session() as session:
        existe = (
            await session.execute(
                select(Message.client_message_id)
                .where(
                    Message.tenant_id == _tenant(),
                    Message.client_message_id.like(f"{PREFIJO}:{invoice_id}:%"),
                    Message.status != "failed",
                )
                .limit(1)
            )
        ).first()
    if existe is None:
        return None
    partes = (existe[0] or "").split(":")
    return int(partes[3]) if len(partes) > 3 and partes[3].isdigit() else 0


# ───────────────────────────── una entrega ─────────────────────────────


async def entregar_una(invoice_id: uuid.UUID) -> None:
    """Entrega una factura ya reclamada. Nunca lanza: todo resultado queda en la fila."""
    from core.gateway import pausa_automatica
    from core.gateway.meta_connection_state import motivo_pausa_de_conversacion
    from core.gateway.sender import send_to_conversation

    tenant_id = _tenant()
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Factura).where(
                    Factura.id == invoice_id,
                    Factura.tenant_id == tenant_id,
                    Factura.status == EMITIDA,
                    Factura.delivery_state.in_(POR_ENTREGAR),
                )
            )
        ).scalar_one_or_none()
    if fila is None:
        return
    try:
        if utcnow() - (fila.issued_at or fila.created_at) > VIDA_MAXIMA:
            await _terminal(fila, CADUCADA)
            return
        de_la_tienda = fila.conversation_id is None and fila.channel == CANAL_TIENDA
        if fila.conversation_id is None and not de_la_tienda:
            await _terminal(fila, SIN_CONVERSACION)
            return
        if not fila.pdf_key:
            # El PDF aún no se guardó (lo repara el barrido de la emisión): se espera sin gastar un intento.
            await _cerrar(
                fila,
                estado=fila.delivery_state,
                error=SIN_ARCHIVO,
                delivery_next_at=utcnow() + _espera(1),
            )
            return
        if de_la_tienda:
            # No hay chat: el comprador la descarga desde la página de su pedido (ADR-0235 §11).
            await _cerrar(fila, estado=EN_PAGINA, error=None, delivery_next_at=None)
            return
        async with get_session() as session:
            conversacion = await session.get(Conversation, fila.conversation_id)
            cliente = (
                await session.get(Customer, conversacion.customer_id)
                if conversacion is not None
                else None
            )
        # `get` no filtra por negocio (la RLS sí): la comparación explícita es la segunda barrera.
        if (
            conversacion is None
            or conversacion.tenant_id != tenant_id
            or conversacion.deleted_at is not None
            or cliente is None
        ):
            await _terminal(fila, CONVERSACION_INEXISTENTE)
            return
        if conversacion.customer_id != fila.customer_id:
            # El pedido apunta a la conversación de OTRO cliente: el documento fiscal no se le manda a un tercero.
            await _terminal(fila, CONVERSACION_INEXISTENTE)
            return
        if conversacion.status == "closed":
            await _terminal(fila, CONVERSACION_CERRADA)
            return
        if motivo := await pausa_automatica.motivo_pausa_automatica(conversacion, cliente):
            await _posponer(fila, motivo)
            return
        if motivo := await motivo_pausa_de_conversacion(conversacion):
            await _posponer(fila, motivo)
            return
        if (previo := await _ya_encolado(fila.id)) is not None:
            # Se registra el intento del mensaje vigente: la reconciliación mira SU burbuja, no la de un intento viejo.
            await _cerrar(
                fila,
                estado=ENTREGADA,
                error=None,
                delivered_at=utcnow(),
                delivery_next_at=None,
                delivery_attempts=max(previo, fila.delivery_attempts),
            )
            return
        vista = await emisor_.obtener()
        enlace = archivos.enlace(await archivos.slug_del_negocio(), fila.pdf_key)
        texto = armar_mensaje(vista.delivery_message, fila, enlace)
        intento = fila.delivery_attempts + 1
        try:
            encolado = await send_to_conversation(
                conversacion.id,
                texto,
                client_message_id_prefix=f"{PREFIJO}:{fila.id}:{intento}",
                raise_on_window_expired=True,
            )
        except OutboundWindowExpiredError:
            await _terminal(
                fila, VENTANA_VENCIDA
            )  # fuera de las 24 h solo queda el aviso (la plantilla es de otra HU)
            return
        if not encolado:
            await _fallo(fila, ENVIO_NO_ENCOLADO)
            return
        await _cerrar(
            fila,
            estado=ENTREGADA,
            error=None,
            delivery_attempts=intento,
            delivered_at=utcnow(),
            delivery_next_at=None,
        )
    except Exception as exc:
        # Solo la clase: un error de red o de base trae el texto del mensaje o datos del cliente.
        log.error("invoicing_entrega_fallo", error=type(exc).__name__)
        try:
            await _fallo(fila, ENVIO_FALLO)
        except Exception as exc2:
            log.error("invoicing_entrega_fallo_cierre", error=type(exc2).__name__)


# ───────────────────────────── reconciliación ─────────────────────────────


async def reconciliar() -> int:
    """`entregada` es «encolada»: si la burbuja terminó `failed` en el canal, la factura vuelve a `reintentar`."""
    tenant_id = _tenant()
    desde = utcnow() - VENTANA_RECONCILIAR
    async with get_session() as session:
        candidatas = (
            (
                await session.execute(
                    select(Factura)
                    .where(
                        Factura.tenant_id == tenant_id,
                        Factura.delivery_state == ENTREGADA,
                        Factura.delivered_at > desde,
                    )
                    .order_by(Factura.delivered_at)
                    .limit(LOTE)
                )
            )
            .scalars()
            .all()
        )
    vueltas = 0
    for fila in candidatas:
        async with get_session() as session:
            estados = (
                (
                    await session.execute(
                        select(Message.status).where(
                            Message.tenant_id == tenant_id,
                            Message.client_message_id.like(
                                f"{PREFIJO}:{fila.id}:%"
                            ),  # cualquier intento: el último es el que cuenta
                        )
                    )
                )
                .scalars()
                .all()
            )
        if not estados or any(e != "failed" for e in estados):
            continue
        # Todas las burbujas del último intento fallaron: se reintenta (y cuenta para el tope).
        async with get_session() as session:
            resultado = await session.execute(
                update(Factura)
                .where(
                    Factura.id == fila.id,
                    Factura.tenant_id == tenant_id,
                    Factura.delivery_state == ENTREGADA,
                    Factura.delivery_attempts == fila.delivery_attempts,
                )
                .values(
                    delivery_state=FALLIDA
                    if fila.delivery_attempts >= MAX_ENTREGAS
                    else REINTENTAR,
                    delivery_error=ENVIO_FALLIDO,
                    delivered_at=None,
                    delivery_next_at=utcnow() + _espera(fila.delivery_attempts),
                    updated_at=utcnow(),
                )
            )
        if _filas(resultado) == 1:
            vueltas += 1
            if fila.delivery_attempts >= MAX_ENTREGAS:
                await avisos.avisar(tenant_id, "entrega_fallida", fila.id, fila.order_id)
    return vueltas


# ───────────────────────────── entradas ─────────────────────────────


async def procesar_negocio(tenant_id: uuid.UUID) -> int:
    """Una pasada sobre un negocio: devuelve cuántas facturas intentó entregar."""
    async with tenant_scope(tenant_id):
        try:
            await reconciliar()
        except Exception as exc:  # un fallo aquí no frena las entregas nuevas del negocio
            log.error("invoicing_reconciliar_fallo", error=type(exc).__name__)
        hechas = 0
        while hechas < LOTE:
            reclamadas = await reclamar()
            if not reclamadas:
                break
            for invoice_id in reclamadas:
                await entregar_una(invoice_id)
                hechas += 1
        return hechas


async def _hay_trabajo() -> bool:
    desde = utcnow() - VENTANA_RECONCILIAR
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Factura.id)
                .where(
                    Factura.tenant_id == _tenant(),
                    or_(
                        (Factura.status == EMITIDA) & Factura.delivery_state.in_(POR_ENTREGAR),
                        (Factura.delivery_state == ENTREGADA) & (Factura.delivered_at > desde),
                    ),
                )
                .limit(1)
            )
        ).first()
    return fila is not None


async def procesar_todos() -> int:
    """El cron: recorre los negocios con entregas por hacer. Respeta la política del negocio (`cron_negocio`) y la pausa del
    asistente; un negocio que falla no corta a los demás."""
    from core.gateway import pausa_automatica

    async with get_session() as session:
        negocios = (
            (
                await session.execute(
                    select(Tenant.id).where(Tenant.deleted_at.is_(None), Tenant.status == "active")
                )
            )
            .scalars()
            .all()
        )
    total = 0
    for tenant_id in negocios:
        try:
            async with tenant_scope(tenant_id):
                if not await _hay_trabajo():
                    continue
                if not await debe_correr(tenant_id, CRON):
                    continue
                if await pausa_automatica.negocio_pausado(tenant_id):
                    log.info("invoicing_entrega_negocio_pausado")
                    continue
            hechas = await procesar_negocio(tenant_id)
            total += hechas
            async with tenant_scope(tenant_id):
                await registrar(
                    tenant_id,
                    CRON,
                    acciones=hechas,
                    resumen=f"{hechas} documentos entregados o reintentados",
                )
        except Exception as exc:
            log.error(
                "invoicing_entrega_negocio_fallo",
                tenant_id=str(tenant_id),
                error=type(exc).__name__,
            )
            try:
                async with tenant_scope(tenant_id):
                    await registrar_fallo(tenant_id, CRON, error_class=type(exc).__name__)
            except Exception:
                log.warning("invoicing_entrega_registro_fallo")
    return total
