"""Cita con `referencia` y tipo de cita con correo opcional (HU-INMO-05, ADR-0158).

- `pack_calendar_appointments.referencia` (texto nullable): referencia opaca
  `<pack>:<ref_local>` de lo que originó la cita (p. ej. `pack_inmobiliario:visita:<id>`).
  La compone el core (ADR-0159); el pack de origen se lee de su prefijo.
- `pack_calendar_appointment_types.correo_obligatorio` (bool, por defecto `true` como hoy):
  con `false`, el asistente agenda sin correo y el aviso sale por WhatsApp.

Los ADD COLUMN son de catálogo (sin reescribir la tabla); `lock_timeout` evita quedar en cola
detrás de una transacción larga. El índice de referencia es parcial y de tabla chica.
Ningún dato se pierde en el downgrade salvo las referencias y el flag.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-11
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

_APPTS = "pack_calendar_appointments"
_TYPES = "pack_calendar_appointment_types"
_IDX = "ix_pack_calendar_appts_referencia"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(_APPTS, sa.Column("referencia", sa.Text(), nullable=True))
    op.add_column(
        _TYPES,
        sa.Column("correo_obligatorio", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.create_index(
        _IDX,
        _APPTS,
        ["tenant_id", "referencia"],
        postgresql_where=sa.text("referencia is not null and deleted_at is null"),
    )


def downgrade() -> None:
    op.drop_index(_IDX, table_name=_APPTS)
    op.drop_column(_TYPES, "correo_obligatorio")
    op.drop_column(_APPTS, "referencia")
