"""API de la bandeja de facturación del negocio (ADR-0221 §17, HU-FAC-05).

Todo bajo `/api/v1/pack/invoicing/invoices`, con la sección de permiso `pack_invoicing` (la configuración, aparte, es
`pack_invoicing:config` y solo del propietario). `pack_invoicing` es opt-in (ADR-0169): un colaborador ve la bandeja, con
datos fiscales personales y descargas, solo si el propietario se la concede.

- Leer (listar, detalle, descargar, exportar): lectura de la sección. Aprobar, descartar, reintentar, completar datos,
  consumidor final, declarar verificado y reenviar: escritura. Reintentar una rechazada es de quien tenga el permiso de la
  bandeja, no solo del propietario.
- Una factura de otro negocio responde 404 (la consulta va acotada al negocio y nunca revela si existe).
- Las respuestas llevan `Cache-Control: no-store` (traen datos personales) y los textos van en español claro, nunca el nombre
  interno de un estado. Las descargas son enlaces firmados de 24 horas; descargar y exportar quedan auditados.
- Los modelos de entrada rechazan campos de más (`extra="forbid"`).
"""

from __future__ import annotations

import csv
import io
import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select

from core.api.deps import Principal, require
from core.api.errors import ApiError
from core.db.session import get_session
from core.shared.audit import record_audit
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from pack_invoicing import archivos, emisor, etiquetas, facturas
from pack_invoicing.estados import (
    DESCARTADA,
    EMITIDA,
    EMITIENDO,
    ESPERANDO_DATOS,
    ESTADOS,
    MOTIVOS_CON_CONSULTA,
    PENDIENTE_APROBACION,
    RECHAZADA,
    REQUIERE_REVISION,
    puede_pasar,
)
from pack_invoicing.models import Factura, utcnow

log = get_logger(__name__)

router = APIRouter(prefix="/api/v1/pack/invoicing/invoices", tags=["pack · facturación · bandeja"])

SECCION = "pack_invoicing"
MAX_EXPORTAR = 5000
# Reenviar solo sirve si la causa puede cambiar; con una causa permanente el cron volvería a cerrarla igual y avisaría de nuevo.
REENVIABLES = frozenset({"envio_no_encolado", "envio_fallo", "envio_fallido", "sin_archivo"})
ACTOR = "admin:"


# ───────────────────────────── contratos ─────────────────────────────


class EntregaOut(BaseModel):
    state: str
    label: str
    error: str | None
    error_label: str | None
    delivered_at: datetime | None


class InvoiceItem(BaseModel):
    id: uuid.UUID
    status: str
    status_label: str
    reason: str | None
    reason_label: str | None
    document_type: str | None
    document_label: str
    number: str | None
    order_number: str | None
    customer_name: str | None
    total: Decimal
    currency: str
    created_at: datetime
    issued_at: datetime | None
    data_deadline: datetime | None
    data_overdue: bool
    delivery: EntregaOut | None
    actions: list[str]


class InvoiceList(BaseModel):
    items: list[InvoiceItem]
    total: int
    counts: dict[str, int]


class InvoiceLine(BaseModel):
    description: str
    quantity: Decimal
    unit_price: Decimal
    line_total: Decimal


class InvoiceDetail(InvoiceItem):
    subtotal: Decimal
    discount: Decimal
    tax: Decimal
    lines: list[InvoiceLine]
    customer_data: dict[str, str]
    missing: list[str]
    rejection: str | None
    verified: bool
    has_pdf: bool
    has_xml: bool


class DiscardIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=300)


class CustomerDataIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tax_id_type: str | None = Field(default=None, max_length=10)
    tax_id: str | None = Field(default=None, max_length=40)
    name: str | None = Field(default=None, max_length=160)
    email: str | None = Field(default=None, max_length=254)
    address: str | None = Field(default=None, max_length=300)
    phone: str | None = Field(default=None, max_length=40)


class DownloadOut(BaseModel):
    url: str
    expires_in: int


class ResultOut(BaseModel):
    status: str
    status_label: str


# ───────────────────────────── ayudas ─────────────────────────────


def _tenant(principal: Principal) -> uuid.UUID:
    if principal.tenant_id is None:
        raise ApiError.forbidden("Elige un negocio.")
    return principal.tenant_id


def _admin(principal: Principal) -> uuid.UUID:
    return principal.admin.id


def _sin_cache(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _acciones(f: Factura, *, permite_consumidor_final: bool) -> list[str]:
    """Lo que la persona puede hacer con esta factura AHORA, según la misma tabla de transiciones que usa el servicio."""
    acciones: list[str] = []
    motivo, consulta = f.pending_reason, f.consulta_resultado
    if f.status == ESPERANDO_DATOS:
        acciones += ["complete_data", "discard"]
        if permite_consumidor_final:
            acciones.append("final_consumer")
    elif f.status == PENDIENTE_APROBACION:
        acciones += ["approve", "discard"]
    elif f.status == RECHAZADA:
        acciones += ["retry", "discard"]
    elif f.status == REQUIERE_REVISION:
        if f.pending_reason in MOTIVOS_CON_CONSULTA and consulta is None:
            acciones.append("verify")
        if puede_pasar(f.status, EMITIENDO, pending_reason=motivo, consulta_resultado=consulta):
            acciones.append("retry")
        if puede_pasar(f.status, DESCARTADA, pending_reason=motivo, consulta_resultado=consulta):
            acciones.append("discard")
    elif f.status == EMITIDA:
        if f.pdf_key:
            acciones.append("download")
        if f.delivery_state == "fallida" and f.delivery_error in REENVIABLES:
            acciones.append("resend")
    return acciones


def _item(f: Factura, *, permite_consumidor_final: bool) -> dict[str, Any]:
    datos = f.customer_data or {}
    vencida = f.status == ESPERANDO_DATOS and f.datos_hasta is not None and f.datos_hasta < utcnow()
    entrega = None
    if f.status == EMITIDA:
        entrega = EntregaOut(
            state=f.delivery_state,
            label=etiquetas.entrega(f.delivery_state),
            error=f.delivery_error,
            error_label=etiquetas.entrega_error(f.delivery_error),
            delivered_at=f.delivered_at,
        )
    return {
        "id": f.id,
        "status": f.status,
        "status_label": etiquetas.estado(f.status),
        "reason": f.pending_reason,
        "reason_label": etiquetas.motivo(f.pending_reason),
        "document_type": f.document_type,
        "document_label": etiquetas.tipo(f.document_type),
        "number": f.provider_number,
        "order_number": f.order_number,
        "customer_name": datos.get("name"),
        "total": f.total,
        "currency": f.currency,
        "created_at": f.created_at,
        "issued_at": f.issued_at,
        "data_deadline": f.datos_hasta if f.status == ESPERANDO_DATOS else None,
        "data_overdue": vencida,
        "delivery": entrega,
        "actions": _acciones(f, permite_consumidor_final=permite_consumidor_final),
    }


def _detalle(f: Factura, *, permite_consumidor_final: bool) -> InvoiceDetail:
    from pack_invoicing import datos_cliente

    faltan = datos_cliente.faltantes(f.customer_data or {}, f.document_type) if f.status == ESPERANDO_DATOS else []
    return InvoiceDetail(
        **_item(f, permite_consumidor_final=permite_consumidor_final),
        subtotal=f.subtotal,
        discount=f.discount,
        tax=f.tax,
        lines=[
            InvoiceLine(
                description=str(r.get("description", ""))[:300],
                quantity=Decimal(str(r.get("quantity", 0))),
                unit_price=Decimal(str(r.get("unit_price", 0))),
                line_total=Decimal(str(r.get("line_total", 0))),
            )
            for r in (f.lines or [])
        ],
        customer_data={k: str(v) for k, v in (f.customer_data or {}).items()},
        missing=faltan,
        rejection=etiquetas.RECHAZO if f.status == RECHAZADA else None,
        verified=f.consulta_resultado is not None,
        has_pdf=bool(f.pdf_key),
        has_xml=bool(f.xml_key),
    )


def _como_error(exc: facturas.TransicionInvalida) -> ApiError:
    """Cada código estable del servicio, a su respuesta. `no_existe` es 404: una factura de otro negocio no existe aquí."""
    if exc.codigo == "no_existe":
        return ApiError.not_found("No encontramos ese documento.")
    if exc.codigo == "datos_invalidos":
        return ApiError(422, "invalid_data", "Revisa los datos del cliente.", details={"fields": exc.campos})
    textos = {
        "estado": ("invalid_state", "El documento cambió de estado: recarga y revisa."),
        "apagada": ("invoicing_disabled", "La facturación está apagada: no se pueden emitir documentos nuevos."),
        "sin_consulta": ("verification_required", "Antes de descartar hay que verificar en el portal del proveedor."),
        "consumidor_final_no_permitido": ("final_consumer_not_allowed", "Este negocio no permite emitir a consumidor final."),
    }
    codigo, mensaje = textos.get(exc.codigo, ("invalid_state", "No se puede hacer ahora."))
    return ApiError(409, codigo, mensaje)


async def _cargar(invoice_id: uuid.UUID) -> Factura:
    async with get_session() as session:
        fila = (
            await session.execute(select(Factura).where(Factura.id == invoice_id, Factura.tenant_id == _tenant_actual()))
        ).scalar_one_or_none()
    if fila is None:
        raise ApiError.not_found("No encontramos ese documento.")
    return fila


def _tenant_actual() -> uuid.UUID:
    from core.shared.tenant import get_current_tenant_id

    tid = get_current_tenant_id()
    if tid is None:
        raise RuntimeError("facturación: usar dentro de tenant_scope()")
    return tid


def _escapar_like(texto: str) -> str:
    return texto.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _filtros(
    estado: str | None, tipo: str | None, q: str | None, cliente: str | None, desde: date | None, hasta: date | None
) -> list[Any]:
    cond: list[Any] = [Factura.tenant_id == _tenant_actual()]
    if estado:
        cond.append(Factura.status == estado)
    if tipo:
        cond.append(Factura.document_type == tipo)
    if q and q.strip():
        patron = f"%{_escapar_like(q.strip()[:40])}%"
        cond.append(or_(Factura.provider_number.ilike(patron, escape="\\"), Factura.order_number.ilike(patron, escape="\\")))
    if cliente and cliente.strip():
        cond.append(Factura.customer_data["name"].astext.ilike(f"%{_escapar_like(cliente.strip()[:60])}%", escape="\\"))
    if desde:
        cond.append(Factura.created_at >= datetime.combine(desde, time.min, tzinfo=UTC))
    if hasta:
        cond.append(Factura.created_at <= datetime.combine(hasta, time.max, tzinfo=UTC))
    return cond


# ───────────────────────────── lectura ─────────────────────────────


@router.get("", response_model=InvoiceList)
async def listar(
    response: Response,
    principal: Annotated[Principal, Depends(require(SECCION))],
    status: Annotated[str | None, Query(max_length=30)] = None,
    document_type: Annotated[str | None, Query(max_length=30)] = None,
    q: Annotated[str | None, Query(max_length=40)] = None,
    customer: Annotated[str | None, Query(max_length=60)] = None,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> InvoiceList:
    _sin_cache(response)
    if status is not None and status not in ESTADOS:
        raise ApiError(422, "invalid_filter", "Estado desconocido.")
    tid = _tenant(principal)
    async with tenant_scope(tid):
        vista = await emisor.obtener()
        cond = _filtros(status, document_type, q, customer, date_from, date_to)
        async with get_session() as session:
            filas = (
                await session.execute(
                    select(Factura).where(*cond).order_by(Factura.created_at.desc(), Factura.id.desc()).limit(limit).offset(offset)
                )
            ).scalars().all()
            total = (await session.execute(select(func.count()).select_from(Factura).where(*cond))).scalar_one()
            # Conteo por estado de TODO el negocio (sin los filtros de estado): las pestañas de la bandeja.
            filas_conteo = (
                await session.execute(
                    select(Factura.status, func.count())
                    .where(*_filtros(None, document_type, q, customer, date_from, date_to))
                    .group_by(Factura.status)
                )
            ).all()
    conteos: dict[str, int] = {str(estado_): int(n) for estado_, n in filas_conteo}
    return InvoiceList(
        items=[InvoiceItem(**_item(f, permite_consumidor_final=vista.allow_final_consumer)) for f in filas],
        total=int(total),
        counts={e: conteos.get(e, 0) for e in ESTADOS},
    )


@router.get("/export", response_class=Response)
async def exportar(
    principal: Annotated[Principal, Depends(require(SECCION, write=True))],
    status: Annotated[str | None, Query(max_length=30)] = None,
    document_type: Annotated[str | None, Query(max_length=30)] = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> Response:
    """CSV del historial (sin los datos personales del cliente salvo el nombre). Queda auditado quién lo bajó y cuántas filas."""
    if status is not None and status not in ESTADOS:
        raise ApiError(422, "invalid_filter", "Estado desconocido.")
    tid = _tenant(principal)
    async with tenant_scope(tid):
        async with get_session() as session:
            filas = (
                await session.execute(
                    select(Factura)
                    .where(*_filtros(status, document_type, None, None, date_from, date_to))
                    .order_by(Factura.created_at.desc(), Factura.id.desc())
                    .limit(MAX_EXPORTAR + 1)
                )
            ).scalars().all()
        truncado = len(filas) > MAX_EXPORTAR
        filas = filas[:MAX_EXPORTAR]
        salida = io.StringIO()
        escritor = csv.writer(salida)
        escritor.writerow(["Fecha", "Tipo", "Número", "Pedido", "Cliente", "Estado", "Total", "Moneda"])
        for f in filas:
            escritor.writerow(
                [
                    _celda(f.created_at.date().isoformat()),
                    _celda(etiquetas.tipo(f.document_type)),
                    _celda(f.provider_number or ""),
                    _celda(f.order_number or ""),
                    _celda((f.customer_data or {}).get("name", "")),
                    _celda(etiquetas.estado(f.status)),
                    str(f.total),
                    f.currency,
                ]
            )
        await record_audit(
            actor=f"{ACTOR}{_admin(principal)}", action="invoicing_invoices_exported", input_data={"rows": len(filas), "truncated": truncado}
        )
    return Response(
        content="﻿" + salida.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="facturacion.csv"',
            "Cache-Control": "no-store",
            "X-Export-Truncated": "1" if truncado else "0",
        },
    )


def _celda(valor: str) -> str:
    """Una celda que empieza por `=`, `+`, `-` o `@` la tomaría Excel por fórmula: el nombre lo escribe el cliente."""
    return f"'{valor}" if valor[:1] in ("=", "+", "-", "@", "\t", "\r") else valor


@router.get("/{invoice_id}", response_model=InvoiceDetail)
async def detalle(
    invoice_id: uuid.UUID, response: Response, principal: Annotated[Principal, Depends(require(SECCION))]
) -> InvoiceDetail:
    _sin_cache(response)
    async with tenant_scope(_tenant(principal)):
        vista = await emisor.obtener()
        fila = await _cargar(invoice_id)
        return _detalle(fila, permite_consumidor_final=vista.allow_final_consumer)


@router.get("/{invoice_id}/download", response_model=DownloadOut)
async def descargar(
    invoice_id: uuid.UUID,
    response: Response,
    principal: Annotated[Principal, Depends(require(SECCION, write=True))],
    kind: Literal["pdf", "xml"] = "pdf",
) -> DownloadOut:
    """Un enlace firmado de 24 horas al PDF o al XML. Solo de un documento ya emitido; queda auditado."""
    _sin_cache(response)
    async with tenant_scope(_tenant(principal)):
        fila = await _cargar(invoice_id)
        clave = fila.pdf_key if kind == "pdf" else fila.xml_key
        if fila.status != EMITIDA or not clave:
            raise ApiError.not_found("Ese archivo no está disponible.")
        try:
            enlace = archivos.enlace(await archivos.slug_del_negocio(), clave)
        except ValueError:  # clave que no es de este negocio (slug renombrado o dato viejo): no se firma nada
            raise ApiError.not_found("Ese archivo no está disponible.") from None
        await record_audit(
            actor=f"{ACTOR}{_admin(principal)}",
            action="invoicing_invoice_downloaded",
            input_data={"invoice_id": str(invoice_id), "kind": kind},
        )
    return DownloadOut(url=enlace, expires_in=archivos.ENLACE_TTL_S)


# ───────────────────────────── acciones ─────────────────────────────


async def _resultado(invoice_id: uuid.UUID) -> ResultOut:
    fila = await _cargar(invoice_id)
    return ResultOut(status=fila.status, status_label=etiquetas.estado(fila.status))


@router.post("/{invoice_id}/approve", response_model=ResultOut)
async def aprobar(
    invoice_id: uuid.UUID, response: Response, principal: Annotated[Principal, Depends(require(SECCION, write=True))]
) -> ResultOut:
    _sin_cache(response)
    async with tenant_scope(_tenant(principal)):
        try:
            await facturas.aprobar(invoice_id, _admin(principal))
        except facturas.TransicionInvalida as exc:
            raise _como_error(exc) from None
        return await _resultado(invoice_id)


@router.post("/{invoice_id}/discard", response_model=ResultOut)
async def descartar(
    invoice_id: uuid.UUID,
    payload: DiscardIn,
    response: Response,
    principal: Annotated[Principal, Depends(require(SECCION, write=True))],
) -> ResultOut:
    _sin_cache(response)
    async with tenant_scope(_tenant(principal)):
        try:
            await facturas.descartar(invoice_id, _admin(principal), payload.reason)
        except facturas.TransicionInvalida as exc:
            raise _como_error(exc) from None
        return await _resultado(invoice_id)


@router.post("/{invoice_id}/retry", response_model=ResultOut)
async def reintentar(
    invoice_id: uuid.UUID, response: Response, principal: Annotated[Principal, Depends(require(SECCION, write=True))]
) -> ResultOut:
    _sin_cache(response)
    async with tenant_scope(_tenant(principal)):
        try:
            await facturas.reintentar(invoice_id, _admin(principal))
        except facturas.TransicionInvalida as exc:
            raise _como_error(exc) from None
        return await _resultado(invoice_id)


@router.post("/{invoice_id}/verify", response_model=ResultOut)
async def verificar(
    invoice_id: uuid.UUID, response: Response, principal: Annotated[Principal, Depends(require(SECCION, write=True))]
) -> ResultOut:
    """«Consultar»: el dueño declara que verificó en el portal del proveedor que NO tiene el documento."""
    _sin_cache(response)
    async with tenant_scope(_tenant(principal)):
        try:
            await facturas.declarar_verificado(invoice_id, _admin(principal))
        except facturas.TransicionInvalida as exc:
            raise _como_error(exc) from None
        return await _resultado(invoice_id)


@router.post("/{invoice_id}/data", response_model=ResultOut)
async def completar_datos(
    invoice_id: uuid.UUID,
    payload: CustomerDataIn,
    response: Response,
    principal: Annotated[Principal, Depends(require(SECCION, write=True))],
) -> ResultOut:
    """Completa o corrige los datos del cliente de una factura `esperando_datos` y la reevalúa."""
    _sin_cache(response)
    cambios = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v}
    if not cambios:
        raise ApiError(422, "invalid_data", "Escribe al menos un dato.")
    async with tenant_scope(_tenant(principal)):
        try:
            await facturas.registrar_datos(invoice_id, cambios, actor=f"{ACTOR}{_admin(principal)}")
        except facturas.TransicionInvalida as exc:
            raise _como_error(exc) from None
        return await _resultado(invoice_id)


@router.post("/{invoice_id}/final-consumer", response_model=ResultOut)
async def consumidor_final(
    invoice_id: uuid.UUID, response: Response, principal: Annotated[Principal, Depends(require(SECCION, write=True))]
) -> ResultOut:
    _sin_cache(response)
    async with tenant_scope(_tenant(principal)):
        try:
            await facturas.consumidor_final(invoice_id, actor=f"{ACTOR}{_admin(principal)}")
        except facturas.TransicionInvalida as exc:
            raise _como_error(exc) from None
        return await _resultado(invoice_id)


@router.post("/{invoice_id}/resend", response_model=ResultOut)
async def reenviar(
    invoice_id: uuid.UUID, response: Response, principal: Annotated[Principal, Depends(require(SECCION, write=True))]
) -> ResultOut:
    """Vuelve a la cola de entrega una factura cuyo envío al cliente falló; el cron la manda en minutos."""
    _sin_cache(response)
    async with tenant_scope(_tenant(principal)):
        try:
            await facturas.reenviar_entrega(invoice_id, _admin(principal))
        except facturas.TransicionInvalida as exc:
            raise _como_error(exc) from None
        return await _resultado(invoice_id)
