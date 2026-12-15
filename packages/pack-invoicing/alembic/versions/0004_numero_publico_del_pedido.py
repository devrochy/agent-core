"""pack_invoicing: número público del pedido en la factura (ADR-0221 §16, HU-FAC-04 parte 2).

El cliente elige su factura por el número público de la factura o del pedido (`OC-0001`), filtrado siempre por su
`customer_id`. El pack no puede leer las tablas de comercio, así que el número del pedido viaja en la foto de `order.paid`
y se COPIA a la factura. Las facturas anteriores quedan sin él: se encuentran por el número de la factura.

Cambio aditivo y de solo metadatos (columna nula): no reescribe la tabla.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "pack_invoicing_0004"
down_revision = "pack_invoicing_0003"
branch_labels = None
depends_on = None

INVOICES = "pack_invoicing_invoices"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(INVOICES, sa.Column("order_number", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column(INVOICES, "order_number")
