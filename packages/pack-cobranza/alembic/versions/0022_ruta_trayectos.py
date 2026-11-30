"""Trayectos del plan de ruta (HU-COB-04, SPEC-56).

El plan del día se parte en trayectos de hasta 9 paradas. `orden_clientes` sigue siendo la lista
plana; `trayectos` guarda los cortes. Columna nulable y aditiva: los planes anteriores se leen
como un solo trayecto.

Revision ID: pack_cobranza_0022
Revises: pack_cobranza_0021
Create Date: 2026-11-30
"""
from __future__ import annotations

from alembic import op

revision = "pack_cobranza_0022"
down_revision = "pack_cobranza_0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE pack_cobranza_cartera_optimizada ADD COLUMN IF NOT EXISTS trayectos JSONB")


def downgrade() -> None:
    op.execute("ALTER TABLE pack_cobranza_cartera_optimizada DROP COLUMN IF EXISTS trayectos")
