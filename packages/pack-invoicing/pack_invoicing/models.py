"""Modelos de pack-invoicing — SQLAlchemy sobre su PROPIA Base (invariante nº5 de CLAUDE.md).

Tres tablas de NEGOCIO (ADR-0221 §19): `pack_invoicing_settings` (una fila por negocio: el emisor y las credenciales
selladas del proveedor), `pack_invoicing_invoices` (una factura por pedido) y `pack_invoicing_counters` (el consecutivo
del comprobante interno por `(negocio, prefijo)`).

Excepción declarada a la invariante 8 (ADR-0221 §18): una factura emitida es un documento legal con retención
obligatoria, así que `pack_invoicing_invoices` NO lleva `deleted_at` ni se borra. Las otras dos tablas tampoco: la
configuración es una fila por negocio y el contador solo avanza.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, DateTime, Integer, Numeric, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from core.shared.tenant import get_current_tenant_id


def utcnow() -> datetime:
    from datetime import UTC

    return datetime.now(UTC)


def _tenant_or_raise() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


class TenantMixin:
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, default=_tenant_or_raise)


class Base(DeclarativeBase):
    pass


class Ajustes(TenantMixin, Base):
    """Configuración de facturación del negocio (una fila por negocio). Los secretos van en `secretos_cifrados`."""

    __tablename__ = "pack_invoicing_settings"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    mode: Mapped[str] = mapped_column(Text, default="aprobar")  # aprobar | automatico
    tax_id_type: Mapped[str | None] = mapped_column(Text, default=None)  # nit | cc | ce
    tax_id: Mapped[str | None] = mapped_column(Text, default=None)
    legal_name: Mapped[str | None] = mapped_column(Text, default=None)
    tax_regime: Mapped[str | None] = mapped_column(Text, default=None)
    address: Mapped[str | None] = mapped_column(Text, default=None)
    billing_email: Mapped[str | None] = mapped_column(Text, default=None)
    prefix: Mapped[str] = mapped_column(Text, default="CI")
    vat_responsible: Mapped[bool] = mapped_column(Boolean, default=False)
    vat_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("0"))
    provider: Mapped[str | None] = mapped_column(Text, default=None)
    # Credenciales del proveedor: JSON sellado con AES-GCM y AAD `pack_invoicing:<tenant_id>:<settings_id>`.
    secretos_cifrados: Mapped[str | None] = mapped_column(Text, default=None)
    # Últimos caracteres de cada credencial, calculados al guardar: es lo único que el panel puede mostrar.
    credential_hints: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    allow_final_consumer: Mapped[bool] = mapped_column(Boolean, default=False)
    data_deadline_hours: Mapped[int] = mapped_column(Integer, default=72)
    delivery_message: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Factura(TenantMixin, Base):
    """Un documento por pedido (ADR-0221 §5): copia congelada de renglones, montos, emisor y cliente."""

    __tablename__ = "pack_invoicing_invoices"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    channel: Mapped[str | None] = mapped_column(Text, default=None)
    order_number: Mapped[str | None] = mapped_column(Text, default=None)  # número público del pedido (OC-0001)
    payment_method: Mapped[str] = mapped_column(Text, nullable=False)
    document_type: Mapped[str | None] = mapped_column(Text, default=None)
    prefix: Mapped[str | None] = mapped_column(Text, default=None)
    number: Mapped[int | None] = mapped_column(Integer, default=None)
    provider_number: Mapped[str | None] = mapped_column(Text, default=None)  # número completo del proveedor
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)  # fecha del documento
    currency: Mapped[str] = mapped_column(Text, default="COP")
    lines: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    subtotal: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0"))
    discount: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0"))
    total: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0"))
    # IVA incluido en el total y la tarifa aplicada: se congelan con el documento (ADR-0221 §10).
    tax: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0"))
    vat_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), default=None)
    issuer: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    customer_data: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(Text, default="esperando_datos")
    pending_reason: Mapped[str | None] = mapped_column(Text, default=None)
    datos_hasta: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    rejection_code: Mapped[str | None] = mapped_column(Text, default=None)
    provider_document_id: Mapped[str | None] = mapped_column(Text, default=None)
    discarded_reason: Mapped[str | None] = mapped_column(Text, default=None)
    discarded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    intento: Mapped[int] = mapped_column(Integer, default=1)  # número de la llave de idempotencia del proveedor
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    last_error: Mapped[str | None] = mapped_column(Text, default=None)  # solo códigos, nunca cuerpos del proveedor
    consultado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    consulta_resultado: Mapped[str | None] = mapped_column(Text, default=None)
    pdf_key: Mapped[str | None] = mapped_column(Text, default=None)
    xml_key: Mapped[str | None] = mapped_column(Text, default=None)
    delivery_state: Mapped[str] = mapped_column(Text, default="pendiente")
    delivery_attempts: Mapped[int] = mapped_column(Integer, default=0)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    delivery_error: Mapped[str | None] = mapped_column(Text, default=None)
    delivery_next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    delivery_locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    resends: Mapped[int] = mapped_column(Integer, default=0)
    last_resend_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Contador(TenantMixin, Base):
    """Último consecutivo por `(negocio, prefijo)`; se avanza con `pack_invoicing_next_seq`, nunca a mano."""

    __tablename__ = "pack_invoicing_counters"

    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_tenant_or_raise)
    prefix: Mapped[str] = mapped_column(Text, primary_key=True)
    last_seq: Mapped[int] = mapped_column(Integer, default=0)
