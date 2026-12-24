"""Vencimiento propio del link de pago (adenda 2026-12-23 de ADR-0067, HU-TDA-06).

`expires_at` nulo en las transacciones anteriores: conservan el cálculo con `created_at` y la vigencia de la cuenta.
La reversa conserva la columna: es aditiva y la versión anterior no la mira.

Revision ID: pack_payments_0005
Revises: pack_payments_0004
Create Date: 2026-12-23
"""

from __future__ import annotations

from alembic import op

revision = "pack_payments_0005"
down_revision = "pack_payments_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE pack_payments_transactions ADD COLUMN IF NOT EXISTS expires_at timestamptz")


def downgrade() -> None:
    pass
