"""Inventario: único (tenant_id, variant_id) y stock no negativo (ADR-0230 §5).

Antes de crear el índice único se comprueba que no haya duplicados; si los hay, la migración falla con
la lista de variantes para resolverlos a mano (no se borra stock sin que alguien lo mire). El CHECK
`stock_quantity >= 0` se crea `NOT VALID`: protege las escrituras nuevas sin escanear ni fallar por
filas antiguas; se valida aparte cuando se limpie el histórico.

Revision ID: crm_0024
Revises: crm_0023
Create Date: 2026-12-12
"""

from __future__ import annotations

from alembic import op

revision = "crm_0024"
down_revision = "crm_0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        DO $$
        DECLARE dup text;
        BEGIN
            SELECT string_agg(tenant_id::text || ':' || variant_id::text, ', ') INTO dup FROM (
                SELECT tenant_id, variant_id FROM pack_commerce_inventory
                GROUP BY tenant_id, variant_id HAVING count(*) > 1 LIMIT 20
            ) d;
            IF dup IS NOT NULL THEN
                RAISE EXCEPTION 'Inventario duplicado (tenant:variante): %', dup;
            END IF;
        END $$
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_pack_commerce_inventory_tenant_variant "
        "ON pack_commerce_inventory (tenant_id, variant_id)"
    )
    op.execute(
        "ALTER TABLE pack_commerce_inventory ADD CONSTRAINT ck_pack_commerce_inventory_stock_no_negativo "
        "CHECK (stock_quantity >= 0) NOT VALID"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE pack_commerce_inventory DROP CONSTRAINT IF EXISTS ck_pack_commerce_inventory_stock_no_negativo")
    op.execute("DROP INDEX IF EXISTS uq_pack_commerce_inventory_tenant_variant")
