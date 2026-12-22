"""HU-PERS-07: hora del aviso y último aviso emitido de cada recordatorio.

Aditiva: `hora` (08:00 en la hora del negocio si no se dijo) y `avisado_para` (el instante del último aviso
emitido; cambiar fecha, hora o aviso previo produce otro instante y vuelve a avisar).

Revision ID: pack_personal_0002
Revises: pack_personal_0001
"""

from __future__ import annotations

from alembic import op

revision = "pack_personal_0002"
down_revision = "pack_personal_0001"
branch_labels = None
depends_on = None

TABLA = "pack_personal_recordatorios"


def upgrade() -> None:
    op.execute(f"ALTER TABLE {TABLA} ADD COLUMN hora time NOT NULL DEFAULT '08:00'")
    op.execute(f"ALTER TABLE {TABLA} ADD COLUMN avisado_para timestamptz")


def downgrade() -> None:
    op.execute(f"ALTER TABLE {TABLA} DROP COLUMN avisado_para")
    op.execute(f"ALTER TABLE {TABLA} DROP COLUMN hora")
