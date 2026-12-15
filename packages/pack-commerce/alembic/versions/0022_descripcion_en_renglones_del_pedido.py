"""Descripción congelada en los renglones del pedido (ADR-0221 §4, HU-FAC-06).

`pack_commerce_order_items.description` guarda lo que se vendió (nombre del producto y atributos de la
variante) al crear el renglón, para que la foto del pedido que viaja en `order.paid` y `order.delivered`
no dependa del catálogo vivo. `ADD COLUMN` nullable sin default es solo metadato (sin reescritura). Los
pedidos anteriores a esta migración quedan en NULL: la foto usa el nombre vigente de la variante, regla
escrita en `pack_commerce/foto_pedido.py`.

Revision ID: crm_0022
Revises: crm_0021
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op

revision = "crm_0022"
down_revision = "crm_0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE pack_commerce_order_items ADD COLUMN IF NOT EXISTS description text")


def downgrade() -> None:
    # Pierde las descripciones congeladas; los eventos nuevos usarían el nombre vigente de la variante.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE pack_commerce_order_items DROP COLUMN IF EXISTS description")
