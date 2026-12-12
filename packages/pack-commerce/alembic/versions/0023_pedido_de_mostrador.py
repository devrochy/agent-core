"""Pedido de mostrador: origen, autor, descuento, stock descontado y pedido sin conversación (ADR-0230).

Todo es metadato (sin reescritura de tabla):

- `orders.origin` (`agente` por defecto, `mostrador`), `orders.created_by` (usuario que lo creó, nulo
  para el agente) y `orders.discount` (descuento del pedido; nulo si no lo hay, y entonces la foto usa
  el de la cotización).
- `order_items.stock_descontado`: cantidad realmente descontada del inventario (HU-MOS-03 repone ese
  valor, no `quantity`). Nulo en renglones anteriores: se repone `quantity`.
- `orders.conversation_id` pasa a ser opcional: un pedido de mostrador no tiene conversación.

Reversible solo mientras no existan pedidos de mostrador (sin conversación): el downgrade de
`conversation_id` falla con un mensaje claro si los hay. El rollback real es no exponer la ruta.

Revision ID: crm_0023
Revises: crm_0022
Create Date: 2026-12-12
"""

from __future__ import annotations

from alembic import op

revision = "crm_0023"
down_revision = "crm_0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE pack_commerce_orders ADD COLUMN IF NOT EXISTS origin text NOT NULL DEFAULT 'agente'")
    op.execute(
        "ALTER TABLE pack_commerce_orders ADD CONSTRAINT ck_pack_commerce_orders_origin "
        "CHECK (origin IN ('agente', 'mostrador')) NOT VALID"
    )
    op.execute("ALTER TABLE pack_commerce_orders ADD COLUMN IF NOT EXISTS created_by uuid")
    op.execute("ALTER TABLE pack_commerce_orders ADD COLUMN IF NOT EXISTS discount numeric(12,2)")
    op.execute("ALTER TABLE pack_commerce_order_items ADD COLUMN IF NOT EXISTS stock_descontado integer")
    op.execute("ALTER TABLE pack_commerce_orders ALTER COLUMN conversation_id DROP NOT NULL")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pack_commerce_orders WHERE conversation_id IS NULL) THEN
                RAISE EXCEPTION 'No se puede revertir crm_0023: hay pedidos de mostrador sin conversación';
            END IF;
        END $$
        """
    )
    op.execute("ALTER TABLE pack_commerce_orders ALTER COLUMN conversation_id SET NOT NULL")
    op.execute("ALTER TABLE pack_commerce_order_items DROP COLUMN IF EXISTS stock_descontado")
    op.execute("ALTER TABLE pack_commerce_orders DROP COLUMN IF EXISTS discount")
    op.execute("ALTER TABLE pack_commerce_orders DROP COLUMN IF EXISTS created_by")
    op.execute("ALTER TABLE pack_commerce_orders DROP CONSTRAINT IF EXISTS ck_pack_commerce_orders_origin")
    op.execute("ALTER TABLE pack_commerce_orders DROP COLUMN IF EXISTS origin")
