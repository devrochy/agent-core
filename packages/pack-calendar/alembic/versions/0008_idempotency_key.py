"""Cita con `idempotency_key` para la capacidad de agenda del core (HU-INMO-06, ADR-0159).

`pack_calendar_appointments.idempotency_key` (texto nullable) + índice único parcial
`(tenant_id, idempotency_key)` para citas vivas: dos `reservar` con la misma clave dejan una sola
cita. Las citas del asistente y del panel quedan en NULL (no entran en el índice).

ADD COLUMN nullable es de catálogo; el índice único parcial se crea sobre una columna toda NULL,
así que no hay duplicados que revisar. `lock_timeout` evita quedar en cola detrás de una
transacción larga.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-11
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_APPTS = "pack_calendar_appointments"
_IDX = "uq_pack_calendar_appts_idempotency"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(_APPTS, sa.Column("idempotency_key", sa.Text(), nullable=True))
    op.create_index(
        _IDX,
        _APPTS,
        ["tenant_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key is not null and deleted_at is null"),
    )


def downgrade() -> None:
    op.drop_index(_IDX, table_name=_APPTS)
    op.drop_column(_APPTS, "idempotency_key")
