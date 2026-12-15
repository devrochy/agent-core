"""pack_invoicing: cola de entrega por el canal (ADR-0221 §15, HU-FAC-04).

- `delivery_next_at`: cuándo se vuelve a intentar entregar (espera creciente o pausa del negocio o de la conexión).
- `delivery_locked_until`: candado de 5 minutos del cron `entregar`. Es aparte del de la emisión (`locked_until`).
- Índice parcial de la cola: el cron busca por `(negocio, delivery_next_at)` solo entre las `emitida` con entrega por hacer.

Cambio aditivo y de solo metadatos (columnas nulas): no reescribe la tabla.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "pack_invoicing_0003"
down_revision = "pack_invoicing_0002"
branch_labels = None
depends_on = None

INVOICES = "pack_invoicing_invoices"
INDICE = "ix_pack_invoicing_invoices_entrega"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        INVOICES, sa.Column("delivery_next_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        INVOICES, sa.Column("delivery_locked_until", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_index(
        INDICE,
        INVOICES,
        ["tenant_id", "delivery_next_at"],
        postgresql_where=sa.text(
            "status = 'emitida' AND delivery_state IN ('pendiente', 'reintentar')"
        ),
    )


def downgrade() -> None:
    op.drop_index(INDICE, table_name=INVOICES)
    op.drop_column(INVOICES, "delivery_locked_until")
    op.drop_column(INVOICES, "delivery_next_at")
