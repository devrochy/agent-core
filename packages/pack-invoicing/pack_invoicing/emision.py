"""Motor de emisión: la fila es la cola (ADR-0221 §8, §11 y §13, HU-FAC-03).

El cron `pack_invoicing.emitir` (y la tarea `emitir_factura`, que solo acelera) reclaman filas `emitiendo` con un
`UPDATE … WHERE status = 'emitiendo' AND (locked_until IS NULL OR locked_until < now()) RETURNING`, que cuenta el intento
y fija un candado de 5 minutos: dos workers nunca toman la misma fila. Sin candados de Redis.

- `comprobante_interno` y `simulado` se emiten en UNA transacción: el consecutivo y el paso a `emitida` se confirman
  juntos o no se confirma ninguno (una factura que no llegó a `emitida` no consume número).
- `factura_electronica` llama al proveedor con la llave `<id>:<intento>`. Desde el segundo intento CONSULTA antes de
  reenviar (el primero pudo haber llegado); un proveedor que no consulta por llave lleva a `requiere_revision` en vez de
  arriesgar un documento duplicado ante la DIAN.
- Un rechazo definitivo (`RECHAZOS_DEFINITIVOS`) → `rechazada`. Cualquier otro fallo → reintento con espera creciente; al
  tope (`MAX_INTENTOS`) → `requiere_revision` / `reintentos_agotados` y un aviso.
- Apagar la facturación NO frena lo que ya está `emitiendo`: lo en vuelo se termina.

El PDF y el XML son un paso aparte y de mejor esfuerzo: su fallo nunca revierte `emitida`; un barrido regenera lo que falte
(el PDF del interno y del simulado se rehace de la fila, es determinista).

Nunca se guarda ni se loguea el cuerpo de una respuesta del proveedor: solo códigos.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select, update

from core.db.models import Tenant
from core.db.session import get_session
from core.shared.facturacion_simulada import simulado_permitido
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id, tenant_scope
from core.shared.tiempo_negocio import ZONA_POR_DEFECTO, zona_del_negocio
from pack_invoicing import archivos, avisos, facturas
from pack_invoicing import emisor as emisor_
from pack_invoicing.destino import CANAL_TIENDA, EN_PAGINA
from pack_invoicing.documento import (
    COMPROBANTE_INTERNO,
    PREFIJO_SIMULADO,
    SIMULADO,
    Documento,
    Parte,
    Renglon,
)
from pack_invoicing.estados import (
    CONSULTA_NO_ENCONTRADA,
    DATOS_VENCIDOS,
    EMITIDA,
    EMITIENDO,
    ESPERANDO_DATOS,
    RECHAZADA,
    REINTENTOS_AGOTADOS,
    REQUIERE_REVISION,
    SIN_CONSULTA_POR_LLAVE,
)
from pack_invoicing.interno import emitir_interno
from pack_invoicing.models import Factura, utcnow
from pack_invoicing.pdf import generar_pdf
from pack_invoicing.providers import ProveedorNoDisponible, construir
from pack_invoicing.providers.base import (
    PROVEEDOR_INCONSISTENTE,
    PROVEEDOR_NO_DISPONIBLE,
    RECHAZOS_DEFINITIVOS,
    ErrorProveedor,
    ResultadoEmision,
)
from pack_invoicing.providers.simulado import NOMBRE as PROVEEDOR_SIMULADO
from pack_invoicing.providers.simulado import ProveedorSimulado
from pack_invoicing.xml import generar_xml

log = get_logger(__name__)

MAX_INTENTOS = 8
BLOQUEO = timedelta(minutes=5)
LOTE = 20
PRESUPUESTO_S = 150  # de la pasada de un negocio: bajo el límite de 300 s del worker y el candado de 5 min
ESPERA_MAXIMA_MIN = 60
CREDENCIAL_SIMULADA = {"api_key": "simulado"}


class _Perdida(Exception):
    """Otro proceso cambió la factura mientras se emitía: no se toca nada (la transacción se revierte)."""


class _SinConsulta(Exception):
    """El proveedor no consulta por llave y ya pudo haber recibido el documento: no se reenvía."""


def _filas(resultado: Any) -> int:
    return int(getattr(resultado, "rowcount", 0) or 0)


def _espera(intentos: int) -> timedelta:
    return timedelta(minutes=min(2 ** max(intentos, 0), ESPERA_MAXIMA_MIN))


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("facturación: usar dentro de tenant_scope()")
    return tenant_id


# ───────────────────────────── plazo de datos ─────────────────────────────


async def vencer_datos() -> int:
    """Facturas `esperando_datos` cuyo plazo (`datos_hasta`) venció: a consumidor final si el negocio lo permite, o marcadas
    `datos_vencidos` con un aviso (el dueño decide). Devuelve cuántas movió."""
    tenant_id = _tenant()
    ahora = utcnow()
    async with get_session() as session:
        vencidas = (
            await session.execute(
                select(Factura.id, Factura.order_id)
                .where(
                    Factura.tenant_id == tenant_id,
                    Factura.status == ESPERANDO_DATOS,
                    Factura.pending_reason.is_(None),
                    Factura.datos_hasta.is_not(None),
                    Factura.datos_hasta < ahora,
                )
                .limit(LOTE)
            )
        ).all()
    if not vencidas:
        return 0
    vista = await emisor_.obtener()
    movidas = 0
    for invoice_id, order_id in vencidas:
        try:
            if vista.allow_final_consumer:
                await facturas.consumidor_final(invoice_id)
                movidas += 1
                continue
            async with get_session() as session:
                resultado = await session.execute(
                    update(Factura)
                    .where(
                        Factura.id == invoice_id,
                        Factura.tenant_id == tenant_id,
                        Factura.status == ESPERANDO_DATOS,
                        Factura.pending_reason.is_(None),
                    )
                    .values(pending_reason=DATOS_VENCIDOS, updated_at=utcnow())
                )
            if _filas(resultado) == 1:
                movidas += 1
                await avisos.avisar(tenant_id, "esperando_datos_vencidos", invoice_id, order_id)
        except facturas.TransicionInvalida:
            continue  # apagada o ya cambió: se reevalúa en la próxima pasada
        except Exception as exc:
            log.warning("invoicing_vencer_datos_fallo", error=type(exc).__name__)
    return movidas


# ───────────────────────────── cola ─────────────────────────────


async def reclamar(invoice_id: uuid.UUID | None = None, *, limite: int = 1) -> list[uuid.UUID]:
    """Toma hasta `limite` facturas `emitiendo` listas: cuenta el intento y fija el candado. Atómico por fila. De a una:
    reclamar un lote entero dejaría los candados de las últimas venciéndose mientras las primeras se emiten."""
    tenant_id = _tenant()
    ahora = utcnow()
    listas = [
        Factura.tenant_id == tenant_id,
        Factura.status == EMITIENDO,
        or_(Factura.next_attempt_at.is_(None), Factura.next_attempt_at <= ahora),
        or_(Factura.locked_until.is_(None), Factura.locked_until < ahora),
    ]
    if invoice_id is not None:
        listas.append(Factura.id == invoice_id)
    async with get_session() as session:
        # Primero se eligen (FOR UPDATE SKIP LOCKED) y luego se actualizan por id, en la misma transacción: una
        # subconsulta con LIMIT dentro del UPDATE puede evaluarse más de una vez y tomar filas de más.
        elegidas = (
            (
                await session.execute(
                    select(Factura.id).where(*listas).order_by(Factura.created_at).limit(limite).with_for_update(skip_locked=True)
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
            .values(locked_until=ahora + BLOQUEO, attempts=Factura.attempts + 1, updated_at=ahora)
            .returning(Factura.id)
        )
        return [r[0] for r in filas.all()]


# ───────────────────────────── armado del documento ─────────────────────────────


def _parte_emisor(vista: emisor_.AjustesVista) -> dict[str, Any]:
    return {
        "tax_id_type": vista.tax_id_type,
        "tax_id": vista.tax_id,
        "name": vista.legal_name,
        "tax_regime": vista.tax_regime,
        "address": vista.address,
        "email": vista.billing_email,
    }


def _parte_de(datos: dict[str, Any]) -> Parte:
    return Parte(
        tax_id_type=datos.get("tax_id_type"),
        tax_id=datos.get("tax_id"),
        name=datos.get("name"),
        tax_regime=datos.get("tax_regime"),
        address=datos.get("address"),
        email=datos.get("email"),
    )


def documento_de(
    fila: Factura,
    *,
    emisor: dict[str, Any],
    prefijo: str | None,
    numero: str | None = None,
    emitido_en: datetime | None = None,
    zona: str = ZONA_POR_DEFECTO,
) -> Documento:
    """El documento a emitir, armado SOLO con lo congelado en la fila (nada se recalcula)."""
    return Documento(
        invoice_id=str(fila.id),
        intento=fila.intento,
        document_type=fila.document_type or COMPROBANTE_INTERNO,
        issued_at=(emitido_en or fila.issued_at or utcnow()).isoformat(),
        currency=fila.currency,
        emisor=_parte_de(emisor),
        cliente=_parte_de(fila.customer_data or {}),
        renglones=tuple(
            Renglon(
                description=str(r.get("description") or ""),
                quantity=Decimal(str(r.get("quantity") or 0)),
                unit_price=Decimal(str(r.get("unit_price") or 0)),
                line_total=Decimal(str(r.get("line_total") or 0)),
            )
            for r in (fila.lines or [])
        ),
        subtotal=Decimal(fila.subtotal),
        discount=Decimal(fila.discount),
        tax=Decimal(fila.tax),
        total=Decimal(fila.total),
        prefix=prefijo,
        number=numero,
        zona=zona,
    )


# ───────────────────────────── marcas de estado ─────────────────────────────


async def _marcar_emitida(session, fila: Factura, **valores: Any) -> None:  # type: ignore[no-untyped-def]
    """`emitiendo → emitida` condicional. Si otro proceso ya la cambió, revierte (el consecutivo también)."""
    resultado = await session.execute(
        update(Factura)
        .where(
            Factura.id == fila.id,
            Factura.tenant_id == _tenant(),
            Factura.status == EMITIENDO,
            # Sigo siendo el dueño del intento: si el candado venció y otro worker reclamó la fila, `attempts` cambió.
            Factura.attempts == fila.attempts,
        )
        .values(
            status=EMITIDA,
            locked_until=None,
            next_attempt_at=None,
            last_error=None,
            pending_reason=None,
            updated_at=utcnow(),
            **valores,
        )
    )
    if _filas(resultado) != 1:
        raise _Perdida


def _consecutivo(numero: str) -> int | None:
    return int(numero) if numero.isdigit() and len(numero) < 10 else None


async def _a_revision(fila: Factura, motivo: str, *, codigo: str | None = None) -> None:
    async with get_session() as session:
        resultado = await session.execute(
            update(Factura)
            .where(Factura.id == fila.id, Factura.tenant_id == _tenant(), Factura.status == EMITIENDO)
            .values(
                status=REQUIERE_REVISION,
                pending_reason=motivo,
                last_error=codigo,
                locked_until=None,
                next_attempt_at=None,
                updated_at=utcnow(),
            )
        )
    if _filas(resultado) == 1:
        await avisos.avisar(
            _tenant(), "reintentos_agotados" if motivo == REINTENTOS_AGOTADOS else "requiere_revision", fila.id, fila.order_id
        )


async def _fallo(fila: Factura, codigo: str, *, provider_document_id: str | None = None) -> None:
    """Qué hace el motor con un fallo, según el código (vocabulario cerrado: nada de texto del proveedor)."""
    if codigo in RECHAZOS_DEFINITIVOS:
        async with get_session() as session:
            resultado = await session.execute(
                update(Factura)
                .where(Factura.id == fila.id, Factura.tenant_id == _tenant(), Factura.status == EMITIENDO)
                .values(
                    status=RECHAZADA,
                    rejection_code=codigo,
                    last_error=codigo,
                    provider_document_id=provider_document_id,
                    locked_until=None,
                    next_attempt_at=None,
                    updated_at=utcnow(),
                )
            )
        if _filas(resultado) == 1:
            await avisos.avisar(_tenant(), "rechazada", fila.id, fila.order_id)
        return
    if codigo == PROVEEDOR_INCONSISTENTE:
        # Un documento de otro emisor: reintentar no lo arregla y puede existir ante la DIAN. Lo mira el dueño.
        await _a_revision(fila, REINTENTOS_AGOTADOS, codigo=codigo)
        return
    if fila.attempts >= MAX_INTENTOS:
        await _a_revision(fila, REINTENTOS_AGOTADOS, codigo=codigo)
        return
    async with get_session() as session:
        await session.execute(
            update(Factura)
            .where(Factura.id == fila.id, Factura.tenant_id == _tenant(), Factura.status == EMITIENDO)
            .values(
                last_error=codigo,
                # Un envío real pudo haber llegado: una verificación manual anterior ya no vale para el siguiente intento.
                consulta_resultado=None,
                consultado_at=None,
                next_attempt_at=utcnow() + _espera(fila.attempts),
                locked_until=None,
                updated_at=utcnow(),
            )
        )


# ───────────────────────────── emisión por tipo ─────────────────────────────


async def _emitir_interno(fila: Factura, emisor: dict[str, Any], prefijo: str) -> bytes:
    emitido_en = utcnow()
    doc = documento_de(fila, emisor=emisor, prefijo=prefijo, emitido_en=emitido_en, zona=(await zona_del_negocio()).key)
    async with get_session() as session:
        emitido = await emitir_interno(doc, session=session)
        await _marcar_emitida(
            session,
            fila,
            prefix=prefijo,
            number=emitido.numero,
            provider_number=f"{prefijo}{emitido.numero}",
            issuer=emisor,
            issued_at=emitido_en,
        )
    return emitido.pdf


async def _credenciales_del_simulado(vista: emisor_.AjustesVista) -> dict[str, str]:
    """La clave que el negocio guardó para el simulado (`rechazo` y `caido` fuerzan un resultado, HU-QA-23); sin ella o con
    otro proveedor configurado, la fija: el documento de prueba nace de un pedido cuando el negocio lo tenía así."""
    if vista.provider == PROVEEDOR_SIMULADO:
        guardadas = await emisor_.credenciales_del_proveedor()
        if guardadas.get("api_key"):
            return guardadas
    return CREDENCIAL_SIMULADA


async def _emitir_simulado(fila: Factura, emisor: dict[str, Any], vista: emisor_.AjustesVista) -> tuple[bytes, bytes]:
    if not simulado_permitido():
        raise ErrorProveedor(PROVEEDOR_NO_DISPONIBLE)  # el ambiente dejó de permitirlo: no sale un documento de prueba
    emitido_en = utcnow()
    doc = documento_de(fila, emisor=emisor, prefijo=PREFIJO_SIMULADO, emitido_en=emitido_en, zona=(await zona_del_negocio()).key)
    async with get_session() as session:
        adaptador = ProveedorSimulado(await _credenciales_del_simulado(vista), session=session)
        resultado = await adaptador.emitir(doc)
        await _marcar_emitida(
            session,
            fila,
            prefix=PREFIJO_SIMULADO,
            number=_consecutivo(resultado.number),
            provider_number=f"{PREFIJO_SIMULADO}{resultado.number}",
            provider_document_id=resultado.provider_document_id,
            issuer=emisor,
            issued_at=emitido_en,
        )
    return ProveedorSimulado.archivos(doc, resultado)


async def _emitir_con_proveedor(
    fila: Factura, emisor: dict[str, Any], vista: emisor_.AjustesVista
) -> tuple[ResultadoEmision, Any]:
    if not vista.provider:
        raise ErrorProveedor(PROVEEDOR_NO_DISPONIBLE)
    try:
        adaptador = construir(vista.provider, await emisor_.credenciales_del_proveedor())
    except ProveedorNoDisponible:
        raise ErrorProveedor(PROVEEDOR_NO_DISPONIBLE) from None
    emitido_en = utcnow()
    doc = documento_de(fila, emisor=emisor, prefijo=None, emitido_en=emitido_en)
    resultado: ResultadoEmision | None = None
    if fila.attempts > 1:
        # Un intento anterior pudo llegar al proveedor aunque no recibiéramos respuesta: se consulta antes de reenviar.
        puede_consultar = getattr(adaptador, "soporta_consulta_por_llave", True)
        if not puede_consultar and fila.consulta_resultado != CONSULTA_NO_ENCONTRADA:
            raise _SinConsulta
        if not puede_consultar:
            # El reenvío a ciegas gasta la verificación del dueño: si este envío se pierde, el siguiente ya no la tiene.
            async with get_session() as session:
                await session.execute(
                    update(Factura)
                    .where(Factura.id == fila.id, Factura.tenant_id == _tenant())
                    .values(consulta_resultado=None, consultado_at=None)
                )
        if puede_consultar:
            consulta = await adaptador.consultar(doc)
            if consulta.encontrado and consulta.resultado is not None:
                resultado = consulta.resultado
    if resultado is None:
        resultado = await adaptador.emitir(doc)
    prefijo = resultado.prefix or ""
    async with get_session() as session:
        await _marcar_emitida(
            session,
            fila,
            prefix=resultado.prefix,
            number=_consecutivo(resultado.number),
            provider_number=f"{prefijo}{resultado.number}",
            provider_document_id=resultado.provider_document_id,
            issuer=emisor,
            issued_at=emitido_en,
        )
    return resultado, adaptador


async def _guardar_archivos(invoice_id: uuid.UUID, *, pdf: bytes | None, xml: bytes | None) -> None:
    """Mejor esfuerzo: un fallo aquí no toca `emitida` (el barrido lo repara)."""
    try:
        valores: dict[str, Any] = {}
        if pdf:
            valores["pdf_key"] = (await archivos.guardar_pdf(pdf)).key
        if xml:
            valores["xml_key"] = (await archivos.guardar_xml(xml)).key
        if valores:
            async with get_session() as session:
                await session.execute(
                    update(Factura)
                    .where(Factura.id == invoice_id, Factura.tenant_id == _tenant(), Factura.status == EMITIDA)
                    .values(**valores)
                )
                if "pdf_key" in valores:
                    # Venta de la tienda sin chat: ya se descarga desde la página del pedido (ADR-0235 §11). No le escribe a
                    # nadie, así que no espera al cron de entrega, que se detiene con el asistente en pausa.
                    await session.execute(
                        update(Factura)
                        .where(
                            Factura.id == invoice_id,
                            Factura.tenant_id == _tenant(),
                            Factura.status == EMITIDA,
                            Factura.channel == CANAL_TIENDA,
                            Factura.conversation_id.is_(None),
                        )
                        .values(delivery_state=EN_PAGINA, delivery_error=None, delivery_next_at=None)
                    )
    except Exception as exc:
        log.warning("invoicing_archivos_fallo", error=type(exc).__name__)


async def emitir_una(invoice_id: uuid.UUID) -> None:
    """Emite una factura ya reclamada. Nunca lanza: todo fallo queda en la fila."""
    tenant_id = _tenant()
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Factura).where(Factura.id == invoice_id, Factura.tenant_id == tenant_id, Factura.status == EMITIENDO)
            )
        ).scalar_one_or_none()
    if fila is None:
        return
    try:
        vista = await emisor_.obtener()
        emisor = fila.issuer or _parte_emisor(vista)
        pdf: bytes | None = None
        xml: bytes | None = None
        adaptador = None
        resultado: ResultadoEmision | None = None
        if fila.document_type == SIMULADO:
            pdf, xml = await _emitir_simulado(fila, emisor, vista)
        elif fila.document_type == COMPROBANTE_INTERNO:
            pdf = await _emitir_interno(fila, emisor, fila.prefix or vista.prefix)
        else:
            resultado, adaptador = await _emitir_con_proveedor(fila, emisor, vista)
    except _Perdida:
        log.info("invoicing_emision_perdida")  # otro proceso la cambió; no hay nada que deshacer
        return
    except _SinConsulta:
        await _a_revision(fila, SIN_CONSULTA_POR_LLAVE, codigo=SIN_CONSULTA_POR_LLAVE)
        return
    except ErrorProveedor as exc:
        await _fallo(fila, exc.codigo, provider_document_id=exc.provider_document_id)
        return
    except Exception as exc:
        # Solo la clase: un error de SQLAlchemy o de red trae datos del documento.
        log.error("invoicing_emision_fallo", error=type(exc).__name__)
        await _fallo(fila, PROVEEDOR_NO_DISPONIBLE)
        return
    if resultado is not None and adaptador is not None:
        pdf, xml = await _descargar(adaptador, resultado.provider_document_id)
    await _guardar_archivos(invoice_id, pdf=pdf, xml=xml)


async def _descargar(adaptador: Any, provider_document_id: str) -> tuple[bytes | None, bytes | None]:
    pdf = xml = None
    try:
        pdf = await adaptador.descargar_pdf(provider_document_id)
        xml = await adaptador.descargar_xml(provider_document_id)
    except Exception as exc:
        log.warning("invoicing_descarga_fallo", error=type(exc).__name__)
    return pdf, xml


# ───────────────────────────── barrido de archivos ─────────────────────────────


async def barrer_archivos() -> int:
    """Regenera el PDF de las `emitida` sin archivo (el interno y el simulado salen de la fila; el de un proveedor se
    descarga de nuevo). Mejor esfuerzo y acotado."""
    tenant_id = _tenant()
    antes = utcnow() - timedelta(minutes=2)  # no pisa una emisión que aún está guardando sus archivos
    async with get_session() as session:
        filas = (
            (
                await session.execute(
                    select(Factura)
                    .where(
                        Factura.tenant_id == tenant_id,
                        Factura.status == EMITIDA,
                        Factura.pdf_key.is_(None),
                        Factura.updated_at < antes,
                    )
                    .order_by(Factura.updated_at)
                    .limit(LOTE)
                )
            )
            .scalars()
            .all()
        )
    hechas = 0
    for fila in filas:
        try:
            pdf: bytes | None = None
            xml: bytes | None = None
            if fila.document_type in (SIMULADO, COMPROBANTE_INTERNO):
                doc = documento_de(
                    fila,
                    emisor=fila.issuer or {},
                    prefijo=fila.prefix,
                    numero=str(fila.number or ""),
                    zona=(await zona_del_negocio()).key,
                )
                pdf = generar_pdf(doc)
                xml = generar_xml(doc) if fila.document_type == SIMULADO else None
            else:
                vista = await emisor_.obtener()
                if vista.provider and fila.provider_document_id:
                    adaptador = construir(vista.provider, await emisor_.credenciales_del_proveedor())
                    pdf, xml = await _descargar(adaptador, fila.provider_document_id)
            if pdf:
                await _guardar_archivos(fila.id, pdf=pdf, xml=xml)
                hechas += 1
            async with get_session() as session:  # rota: una fila que no se deja no frena a las demás ni martilla al proveedor
                await session.execute(
                    update(Factura).where(Factura.id == fila.id, Factura.tenant_id == tenant_id).values(updated_at=utcnow())
                )
        except Exception as exc:
            log.warning("invoicing_barrido_fallo", error=type(exc).__name__)
    return hechas


# ───────────────────────────── entradas ─────────────────────────────


async def agotar_colgadas() -> int:
    """Filas `emitiendo` con el candado vencido y el tope de intentos pasado: un proceso que muere en cada intento nunca
    llega a `_fallo`, así que esto las manda a revisión en lugar de reclamarlas para siempre."""
    tenant_id = _tenant()
    ahora = utcnow()
    async with get_session() as session:
        filas = (
            await session.execute(
                update(Factura)
                .where(
                    Factura.tenant_id == tenant_id,
                    Factura.status == EMITIENDO,
                    Factura.attempts >= MAX_INTENTOS,
                    Factura.locked_until < ahora,
                )
                .values(
                    status=REQUIERE_REVISION,
                    pending_reason=REINTENTOS_AGOTADOS,
                    last_error=PROVEEDOR_NO_DISPONIBLE,
                    locked_until=None,
                    next_attempt_at=None,
                    updated_at=ahora,
                )
                .returning(Factura.id, Factura.order_id)
            )
        ).all()
    for invoice_id, order_id in filas:
        await avisos.avisar(tenant_id, "reintentos_agotados", invoice_id, order_id)
    return len(filas)


async def _tanda(invoice_id: uuid.UUID | None = None) -> int:
    """Reclama y emite de a una, hasta `LOTE` o hasta agotar el presupuesto de tiempo (por debajo del límite del worker)."""
    inicio = time.monotonic()
    hechas = 0
    while hechas < LOTE and time.monotonic() - inicio < PRESUPUESTO_S:
        reclamadas = await reclamar(invoice_id)
        if not reclamadas:
            break
        for reclamada in reclamadas:
            try:
                await emitir_una(reclamada)
            except Exception as exc:  # `_fallo` también escribe en la base: si cae, el candado vence y se reintenta
                log.error("invoicing_emision_fallo_tanda", error=type(exc).__name__)
            hechas += 1
        if invoice_id is not None:
            break
    return hechas


async def procesar_negocio(tenant_id: uuid.UUID) -> int:
    """Una pasada del motor sobre un negocio. Devuelve cuántas facturas intentó emitir."""
    async with tenant_scope(tenant_id):
        await vencer_datos()
        await agotar_colgadas()
        hechas = await _tanda()
        await barrer_archivos()
        return hechas


async def procesar_factura(tenant_id: uuid.UUID, invoice_id: uuid.UUID) -> None:
    """La tarea que acelera una emisión puntual. Con una factura de OTRO negocio no encuentra nada (filtro + RLS)."""
    async with tenant_scope(tenant_id):
        await _tanda(invoice_id)


async def _hay_trabajo() -> bool:
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Factura.id)
                .where(
                    Factura.tenant_id == _tenant(),
                    or_(
                        Factura.status.in_((EMITIENDO, ESPERANDO_DATOS)),
                        (Factura.status == EMITIDA) & Factura.pdf_key.is_(None),
                    ),
                )
                .limit(1)
            )
        ).first()
    return fila is not None


async def procesar_todos() -> int:
    """El cron: recorre los negocios y atiende a los que tienen algo por hacer. Uno que falla no corta a los demás."""
    async with get_session() as session:
        negocios = (await session.execute(select(Tenant.id).where(Tenant.deleted_at.is_(None)))).scalars().all()
    total = 0
    for tenant_id in negocios:
        try:
            async with tenant_scope(tenant_id):
                if not await _hay_trabajo():
                    continue
            total += await procesar_negocio(tenant_id)
        except Exception as exc:
            log.error("invoicing_negocio_fallo", tenant_id=str(tenant_id), error=type(exc).__name__)
    return total
