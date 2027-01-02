"""Vínculo de un pedido de la tienda con el WhatsApp de quien lo paga (HU-TDA-15, ADR-0235 §2 y su adenda 2026-12-29).

- `link_code_hash`: SHA-256 del código que viaja en el mensaje de WhatsApp. El código nunca se guarda.
- `linked_at`: cuándo se vinculó. También marca que ya se dio la prórroga de 30 minutos, y desde cuándo valen las fotos.
- `transfer_rejected_at`: primer rechazo que dio 24 horas para corregir. Solo se dan una vez.
- Una conversación tiene un solo pedido vinculado sin pagar: lo garantiza el índice único parcial.

Los índices son parciales: hoy ninguna fila entra en ellos, así que nacen vacíos.

**Reversa:** no quita las columnas, porque dejaría sin conversación a pedidos por pagar. Subir de nuevo es idempotente.

Revision ID: crm_0029
Revises: crm_0028
Create Date: 2026-12-29
"""

from __future__ import annotations

from alembic import op

revision = "crm_0029"
down_revision = "crm_0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE pack_commerce_orders "
        "ADD COLUMN IF NOT EXISTS link_code_hash text, "
        "ADD COLUMN IF NOT EXISTS linked_at timestamptz, "
        "ADD COLUMN IF NOT EXISTS transfer_rejected_at timestamptz"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_pack_commerce_orders_tenant_link_code "
        "ON pack_commerce_orders (tenant_id, link_code_hash) WHERE link_code_hash IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_pack_commerce_orders_tenant_linked_conversation "
        "ON pack_commerce_orders (tenant_id, conversation_id) "
        "WHERE linked_at IS NOT NULL AND status = 'abierto' AND payment_status <> 'pagado' AND deleted_at IS NULL"
    )


def downgrade() -> None:
    pass
