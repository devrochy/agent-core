"""Contacto del comprador y token público de un pedido de la tienda (HU-TDA-07, ADR-0235 §2 y §5).

- `buyer_customer_id`: el cliente web que creó esta compra. `customer_id` puede pasar al de WhatsApp al vincularse.
- `buyer_phone` (E.164) y `buyer_email`: lo que escribió el comprador, sin verificar. Solo para atender el pedido.
- `public_token_hash`: SHA-256 del token con el que el comprador consulta su pedido. El token nunca se guarda.

Los índices son parciales: hoy ninguna fila entra en ellos, así que nacen vacíos.

**Reversa:** no quita las columnas, porque borraría el contacto de pedidos por entregar. Subir de nuevo es idempotente.

Revision ID: crm_0028
Revises: crm_0027
Create Date: 2026-12-27
"""

from __future__ import annotations

from alembic import op

revision = "crm_0028"
down_revision = "crm_0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE pack_commerce_orders "
        "ADD COLUMN IF NOT EXISTS buyer_customer_id uuid, "
        "ADD COLUMN IF NOT EXISTS buyer_phone text, "
        "ADD COLUMN IF NOT EXISTS buyer_email text, "
        "ADD COLUMN IF NOT EXISTS public_token_hash text"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_pack_commerce_orders_tenant_token "
        "ON pack_commerce_orders (tenant_id, public_token_hash) WHERE public_token_hash IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_pack_commerce_orders_tenant_buyer_phone "
        "ON pack_commerce_orders (tenant_id, buyer_phone) WHERE buyer_phone IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_pack_commerce_orders_tenant_buyer "
        "ON pack_commerce_orders (tenant_id, buyer_customer_id) WHERE buyer_customer_id IS NOT NULL"
    )


def downgrade() -> None:
    pass
