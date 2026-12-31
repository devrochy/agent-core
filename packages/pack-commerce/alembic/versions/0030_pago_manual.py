"""Pago manual del pedido: cómo pagó el cliente, quién lo registró y cuándo (HU-MOS-02, adenda de ADR-0231).

- `paid_method`: con qué se pagó de verdad (`efectivo`, `datafono`, `transferencia`). `payment_method` sigue siendo lo
  acordado. Nulo si nadie lo dijo: pasarela, comprobante, contraentrega o un cliente anterior de la API.
- `paid_reference`: número del recibo del datáfono o de la transferencia.
- `cash_received` y `cash_change`: lo que entregó el cliente en efectivo y lo que se le devolvió.
- `paid_by` y `paid_at`: no cambian al devolver el dinero, a diferencia de `payment_status_changed_by/at`.
- `payment_idempotency_key`: la clave con la que se registró, para reconocer un reintento.

Todas las columnas nacen nulas: no hay reescritura de la tabla.

**Reversa:** quita las columnas y con ellas esos datos. El rollback normal es el del código, que las ignora.

Revision ID: crm_0030
Revises: crm_0029
Create Date: 2026-12-31
"""

from __future__ import annotations

from alembic import op

revision = "crm_0030"
down_revision = "crm_0029"
branch_labels = None
depends_on = None

_CHECK = "ck_pack_commerce_orders_paid_method"
_COLUMNAS = {
    "paid_method": "text",
    "paid_reference": "text",
    "cash_received": "numeric(12,2)",
    "cash_change": "numeric(12,2)",
    "paid_by": "uuid",
    "paid_at": "timestamptz",
    "payment_idempotency_key": "text",
}


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE pack_commerce_orders " + ", ".join(f"ADD COLUMN IF NOT EXISTS {c} {t}" for c, t in _COLUMNAS.items())
    )
    # Se valida en la misma transacción, como `crm_0027`: son pocos miles de filas y todas nacen nulas.
    op.execute(
        f"ALTER TABLE pack_commerce_orders DROP CONSTRAINT IF EXISTS {_CHECK}, "
        f"ADD CONSTRAINT {_CHECK} CHECK (paid_method IN ('efectivo', 'datafono', 'transferencia')) NOT VALID"
    )
    op.execute(f"ALTER TABLE pack_commerce_orders VALIDATE CONSTRAINT {_CHECK}")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"ALTER TABLE pack_commerce_orders DROP CONSTRAINT IF EXISTS {_CHECK}")
    op.execute("ALTER TABLE pack_commerce_orders " + ", ".join(f"DROP COLUMN IF EXISTS {c}" for c in _COLUMNAS))
