"""Tablas propias del plugin (prefijo crm_ para no chocar con el core).

Esquema adaptado de agent-sale (migraciones 0005-0056) a las convenciones de
agent-core: Base propia, FK lógica (UUID sin ForeignKey física), árbol Alembic
propio con version_table separada.

Dominios:
- leads: captura y calificación de prospectos.
- catálogo: productos, variantes (precio real por variante), categorías en árbol,
  complementos (venta cruzada) e inventario por variante.
- promociones: temporada/volumen/campaña con elegibilidad multidimensional.
- ventas: cotizaciones inmutables -> pedidos con estado y método de pago/entrega.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import Boolean, DateTime, Index, Integer, Numeric, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from core.shared.exceptions import PluginError
from core.shared.tenant import get_current_tenant_id


def utcnow() -> datetime:
    return datetime.now(UTC)


def _tenant_or_raise() -> uuid.UUID:
    """tenant_id de cada INSERT. Fail-fast: sin tenant_scope, error claro (no silencioso)."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise PluginError("pack_commerce", "INSERT pack_commerce_* sin tenant_scope")
    return tenant_id


class TenantMixin:
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, default=_tenant_or_raise
    )


class Base(DeclarativeBase):
    pass


# Los leads (`pack_commerce_leads`, `pack_commerce_lead_stage_changes`, `pack_commerce_lead_followups`) son del core
# desde ADR-0193 (`core.db.models.Lead*`, migración 0146). Las tablas siguen en la base, sin escrituras, hasta una HU
# que las retire; `agent-core db copiar-leads` las lee con SQL. Ningún código del pack las usa.


class Category(TenantMixin, Base):
    """Categoría de productos en árbol auto-referenciado."""

    __tablename__ = "pack_commerce_categories"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    name: Mapped[str] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CategoryComplement(TenantMixin, Base):
    """Pares de categorías complementarias para venta cruzada (recomendar_producto)."""

    __tablename__ = "pack_commerce_category_complements"
    __table_args__ = (
        __import__("sqlalchemy").PrimaryKeyConstraint(
            "category_id", "complementary_category_id", name="pk_crm_cat_complement"
        ),
    )

    category_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    complementary_category_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))


class Product(TenantMixin, Base):
    __tablename__ = "pack_commerce_products"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text, default="")
    image_url: Mapped[str | None] = mapped_column(Text)
    # HU-CRM-05: foto subida al controlador único (`<slug>/productos/...`); gana sobre image_url.
    image_key: Mapped[str | None] = mapped_column(Text)
    category_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))  # FK lógica a crm_categories
    ally_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)  # FK lógica (HU-CRM-03)
    has_variants: Mapped[bool] = mapped_column(Boolean, default=False)
    # Datos de prueba (HU-QA-10): un producto sembrado se retira con borrado lógico.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ProductVariant(TenantMixin, Base):
    __tablename__ = "pack_commerce_product_variants"
    __table_args__ = (
        Index("uq_crm_variants_tenant_sku", "tenant_id", "sku", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))  # FK lógica a crm_products
    sku: Mapped[str] = mapped_column(Text)
    attributes: Mapped[dict] = mapped_column(JSONB, default=dict)  # {"talla": "M"} | {} si sin atributos
    price: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Inventory(TenantMixin, Base):
    __tablename__ = "pack_commerce_inventory"
    __table_args__ = (Index("uq_pack_commerce_inventory_tenant_variant", "tenant_id", "variant_id", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    variant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))  # FK lógica a crm_product_variants
    stock_quantity: Mapped[int] = mapped_column(Integer, default=0)
    source: Mapped[str] = mapped_column(Text, default="manual")  # manual | import
    last_synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Ally(TenantMixin, Base):
    """Aliado = proveedor del negocio (HU-CRM-03). Opcional: el módulo se enciende por negocio."""

    __tablename__ = "pack_commerce_allies"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text)
    contact_info: Mapped[dict] = mapped_column(JSONB, default=dict)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ------------------------------------------------------------------ promociones
class Promotion(TenantMixin, Base):
    __tablename__ = "pack_commerce_promotions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    type: Mapped[str] = mapped_column(Text)  # temporada|volumen|campaña
    rules: Mapped[dict] = mapped_column(JSONB, default=dict)
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # elegibilidad multidimensional (todas opcionales; si una línea falla, la promo no aplica)
    category_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    include_child_categories: Mapped[bool] = mapped_column(Boolean, default=True)
    product_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    variant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    # HU-CRM-03: con aliado, la promoción aplica solo si todos los ítems son de ese aliado.
    ally_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    eligible_segments: Mapped[list[str] | None] = mapped_column(ARRAY(Text), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class PromotionRedemption(TenantMixin, Base):
    __tablename__ = "pack_commerce_promotion_redemptions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    promotion_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    customer_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    order_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    redeemed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ------------------------------------------------------------------ ventas
class Quote(TenantMixin, Base):
    """Cotización inmutable: un cambio genera una nueva. Se convierte en pedido al aceptarla."""

    __tablename__ = "pack_commerce_quotes"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))  # FK lógica a conversations
    customer_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))      # FK lógica a customers
    subtotal: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    discount: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    total: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    status: Mapped[str] = mapped_column(Text, default="draft")  # draft|aceptada|convertida|expirada
    applied_promotion_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    follow_up_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Oculta (HU-AOS-71, `crm_0021`): no se lee en el panel, la APK, el agente ni los crons.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class QuoteItem(TenantMixin, Base):
    __tablename__ = "pack_commerce_quote_items"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    quote_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    variant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    quantity: Mapped[int] = mapped_column(Integer)
    unit_price: Mapped[float] = mapped_column(Numeric(12, 2))


class Order(TenantMixin, Base):
    """Pedido confirmado. Estado y pago son dos ejes independientes (ag-sale 0056)."""

    __tablename__ = "pack_commerce_orders"
    __table_args__ = (
        Index("uq_crm_orders_tenant_idem", "tenant_id", "idempotency_key", unique=True),
        Index("uq_crm_orders_tenant_seq", "tenant_id", "order_seq", unique=True),
        Index("ix_pack_commerce_orders_tenant_customer", "tenant_id", "customer_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    quote_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # Nulo en pedidos de mostrador (ADR-0230, `crm_0023`): no nacen de una conversación.
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    origin: Mapped[str] = mapped_column(Text, nullable=False, default="agente")  # agente|mostrador|tienda
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    discount: Mapped[float | None] = mapped_column(Numeric(12, 2), default=None)
    status: Mapped[str] = mapped_column(Text, default="abierto")  # abierto|despachado|entregado|cancelado|expirado
    payment_status: Mapped[str] = mapped_column(Text, default="pendiente")  # pendiente|en_revision|pagado|rechazado|devuelto
    payment_method: Mapped[str] = mapped_column(Text, default="efectivo_contraentrega")  # efectivo_contraentrega|transferencia
    delivery_method: Mapped[str] = mapped_column(Text, default="domicilio")  # domicilio|recoger_en_tienda
    total: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    idempotency_key: Mapped[str] = mapped_column(Text)
    # Link de pago versionado (HU-COM-01): el total manda y, al cambiar, la
    # referencia sube de versión (`OC-0001` -> `OC-0001-r2`) para invalidar el link.
    payment_reference: Mapped[str | None] = mapped_column(Text, default=None)
    payment_link_url: Mapped[str | None] = mapped_column(Text, default=None)
    payment_link_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Numeración por tenant (ADR-0018 + HU-COM-03): la asigna crear_pedido vía
    # crm_next_order_seq(tenant) con el prefijo del negocio; índice único
    # (tenant_id, public_order_number) en la migración crm_0009.
    order_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    public_order_number: Mapped[str] = mapped_column(Text, nullable=False)
    # snapshot de entrega por pedido (el perfil del cliente vive en el core)
    delivery_full_name: Mapped[str | None] = mapped_column(Text, default=None)
    delivery_id_document: Mapped[str | None] = mapped_column(Text, default=None)
    delivery_address: Mapped[str | None] = mapped_column(Text, default=None)
    delivery_municipality: Mapped[str | None] = mapped_column(Text, default=None)
    delivery_city: Mapped[str | None] = mapped_column(Text, default=None)
    status_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    status_reason: Mapped[str | None] = mapped_column(Text, default=None)
    # Revisión manual del pago (SPEC-48, HU-COM-22, crm_0020): quién lo cambió, cuándo y por qué.
    payment_status_changed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    payment_status_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    payment_status_reason: Mapped[str | None] = mapped_column(Text, default=None)
    # Pago registrado a mano (HU-MOS-02, `crm_0030`): con qué se pagó de verdad; `payment_method` es lo acordado.
    paid_method: Mapped[str | None] = mapped_column(Text, default=None)  # efectivo|datafono|transferencia
    paid_reference: Mapped[str | None] = mapped_column(Text, default=None)
    cash_received: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), default=None)
    cash_change: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), default=None)
    # Quién y cuándo se pagó. Una devolución cambia `payment_status_changed_*`, no esto. Sin autor: pago automático.
    paid_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    payment_idempotency_key: Mapped[str | None] = mapped_column(Text, default=None)
    # Cancelación (HU-MOS-03, `crm_0031`): `status_reason` es lo que se lee. Sin motivo si la mandó una app anterior.
    cancel_reason: Mapped[str | None] = mapped_column(Text, default=None)  # cliente_desistio|sin_stock|error_captura|otro
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    cancel_idempotency_key: Mapped[str | None] = mapped_column(Text, default=None)
    cancel_request_hash: Mapped[str | None] = mapped_column(Text, default=None)
    # Identidad del pago aplicado en quien lo cobró (`crm_0027`): otra identidad sobre un pagado es un segundo pago.
    pago_aplicado: Mapped[str | None] = mapped_column(Text, default=None)
    # Al vencer: nulo = preguntar a la pasarela; `sin_respuesta` = se sigue preguntando; `no_llego` = ya decidió alguien.
    pago_consulta: Mapped[str | None] = mapped_column(Text, default=None)
    # Pedido de la tienda (HU-TDA-06, `crm_0027`): hasta cuándo aparta stock. Confirmado por el negocio, no vence.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    # Quien compró en la tienda (HU-TDA-07, `crm_0028`). Sin verificar: solo sirve para atender este pedido.
    buyer_customer_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    buyer_phone: Mapped[str | None] = mapped_column(Text, default=None)  # E.164
    buyer_email: Mapped[str | None] = mapped_column(Text, default=None)
    public_token_hash: Mapped[str | None] = mapped_column(Text, default=None)  # SHA-256; el token no se guarda
    # Transferencia por WhatsApp (HU-TDA-15, `crm_0029`). Al vincularse, `customer_id` y `conversation_id` pasan a ser los
    # de quien escribió; `buyer_customer_id` sigue siendo quien compró.
    link_code_hash: Mapped[str | None] = mapped_column(Text, default=None)  # SHA-256; el código no se guarda
    linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    transfer_rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Oculto (HU-AOS-71, `crm_0021`): no se lee en el panel, la APK, el agente ni los crons. Los índices
    # únicos siguen completos: un pedido oculto conserva su número y su clave de idempotencia.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class OrderItem(TenantMixin, Base):
    __tablename__ = "pack_commerce_order_items"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    variant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    quantity: Mapped[int] = mapped_column(Integer)
    unit_price: Mapped[float] = mapped_column(Numeric(12, 2))
    # Descripción congelada al crear el renglón (ADR-0221 §4, `crm_0022`): lo que se vendió, aunque el
    # producto cambie de nombre. Los pedidos anteriores a la migración la tienen en NULL y los eventos usan
    # el nombre vigente de la variante.
    description: Mapped[str | None] = mapped_column(Text, default=None)
    # Cantidad realmente descontada del inventario (`crm_0023`); nulo en renglones anteriores.
    stock_descontado: Mapped[int | None] = mapped_column(Integer, default=None)
    # Lo que devolvió al cerrarse el pedido (`crm_0027`); se vuelve a descontar si se reabre.
    stock_repuesto: Mapped[int | None] = mapped_column(Integer, default=None)


class OrderReturn(TenantMixin, Base):
    """Devolución de parte de un pedido (HU-MOS-03, `crm_0031`): inventario e historia. No es un reembolso."""

    __tablename__ = "pack_commerce_order_returns"
    __table_args__ = (Index("uq_pack_commerce_order_returns_idem", "tenant_id", "idempotency_key", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    reason: Mapped[str] = mapped_column(Text)  # producto_danado|producto_equivocado|cliente_desistio|otro
    note: Mapped[str | None] = mapped_column(Text, default=None)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    idempotency_key: Mapped[str] = mapped_column(Text)
    request_hash: Mapped[str] = mapped_column(Text)


class OrderReturnItem(TenantMixin, Base):
    __tablename__ = "pack_commerce_order_return_items"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    return_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    order_item_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    quantity: Mapped[int] = mapped_column(Integer)
    # Cuánto volvió al inventario; nulo si el renglón no guardó cuánto había descontado.
    restocked: Mapped[int | None] = mapped_column(Integer, default=None)


class OrderItemBatch(TenantMixin, Base):
    """Idempotencia de agregar_item_pedido: un intento de agregar = una fila."""

    __tablename__ = "pack_commerce_order_item_batches"
    __table_args__ = (
        Index("uq_crm_batches_tenant_idem", "tenant_id", "idempotency_key", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    idempotency_key: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PaymentProof(TenantMixin, Base):
    """Comprobante de una transferencia (SPEC-48, HU-COM-22, crm_0020). Registro del negocio: no se borra.

    `extracted` es lo que leyó la visión (dato no confiable hasta compararlo); `match` es el resultado
    determinista de `evaluar_comprobante` con sus motivos. Idempotente por `(order_id, image_sha256)`."""

    __tablename__ = "pack_commerce_payment_proofs"
    __table_args__ = (
        Index("ix_pack_commerce_payment_proofs_tenant_order", "tenant_id", "order_id", "created_at"),
        Index("ix_pack_commerce_payment_proofs_tenant_sha256", "tenant_id", "image_sha256"),
        Index(
            "uq_pack_commerce_payment_proofs_tenant_order_sha256",
            "tenant_id", "order_id", "image_sha256",
            unique=True,
            postgresql_where=text("deleted_at is null"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    image_key: Mapped[str] = mapped_column(Text, nullable=False)
    image_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    extracted: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    match: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(Text, nullable=False)  # pagado|en_revision|rechazado
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    review_note: Mapped[str | None] = mapped_column(Text, default=None)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Storefront(TenantMixin, Base):
    """La tienda virtual del negocio (HU-TDA-01, ADR-0235, `crm_0025`). Una viva por negocio.

    `status`: borrador|publicada|pausada|retirada. `retirada` la pone solo el cron cuando el negocio lleva 30 días
    sin derecho a la tienda (`ineligible_since`); `retired_from` es el estado que recupera al ponerse al día."""

    __tablename__ = "pack_commerce_storefronts"
    __table_args__ = (
        Index(
            "uq_pack_commerce_storefronts_tenant_viva",
            "tenant_id",
            unique=True,
            postgresql_where=text("deleted_at is null"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="borrador")
    draft_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    published_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    published_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    lock_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    ineligible_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    retired_from: Mapped[str | None] = mapped_column(Text, default=None)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class StorefrontSubdomain(TenantMixin, Base):
    """Una dirección de la tienda (HU-TDA-04, `crm_0026`). La vigente abre la tienda; las demás llevan a ella.

    El nombre también está en `storefront_reserved_names`, que no se libera nunca: `tienda/direccion.py`."""

    __tablename__ = "pack_commerce_storefront_subdomains"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    storefront_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class StorefrontVersion(TenantMixin, Base):
    """Una configuración guardada de la tienda (`crm_0025`). Inmutable: `app_runtime` no puede actualizar `config`."""

    __tablename__ = "pack_commerce_storefront_versions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "storefront_id", "number", name="uq_pack_commerce_storefront_versions_number"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    storefront_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    config: Mapped[dict] = mapped_column(JSONB, nullable=False)
    origin: Mapped[str] = mapped_column(Text, nullable=False, default="manual")  # manual|ia
    base_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    first_published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # HU-TDA-14 (`crm_0032`). Una propuesta de la IA no se publica: se elige, y eso crea otra versión. `needs_*` dice qué
    # exige publicarla y no cambia; lo demás anota que ya se cumplió.
    is_proposal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    needs_preview: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    needs_acceptance: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    previewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    accepted_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    @property
    def falta_ver(self) -> bool:
        return self.needs_preview and self.previewed_at is None

    @property
    def falta_aceptar(self) -> bool:
        return self.needs_acceptance and self.accepted_at is None


class StorefrontGeneration(TenantMixin, Base):
    """Un trabajo de IA que propone la tienda (HU-TDA-14, `crm_0032`). Una activa por negocio.

    `status`: en_cola|corriendo|lista|fallida. `called_at`: cuándo se llamó a la IA; cuenta para el tope diario."""

    __tablename__ = "pack_commerce_storefront_generations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_pack_commerce_storefront_generations_clave"),
        Index(
            "uq_pack_commerce_storefront_generations_activa",
            "tenant_id",
            unique=True,
            postgresql_where=text("status in ('en_cola','corriendo') and deleted_at is null"),
        ),
        Index("ix_pack_commerce_storefront_generations_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    storefront_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False, default="crear")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="en_cola")
    error_code: Mapped[str | None] = mapped_column(Text, default=None)
    idempotency_key: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    input: Mapped[dict] = mapped_column(JSONB, nullable=False)
    result: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), default=None)
    base_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    chosen_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    chosen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    replaced_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    estimated_credits: Mapped[int] = mapped_column(Integer, nullable=False)
    credits: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    called_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
