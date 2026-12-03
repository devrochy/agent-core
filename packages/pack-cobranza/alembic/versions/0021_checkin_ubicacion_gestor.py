"""Check-in del gestor en visitas y pagos, y radio de zona por cartera (HU-COB-03, SPEC-56).

La visita y el pago guardan dónde estaba el gestor al registrarlos y la distancia al cliente,
calculada en el servidor. `zona_estado` ∈ {en_zona, fuera_de_zona, sin_posicion,
sin_referencia}. Columnas aditivas y nulables; el radio por cartera (150 m) es
`NOT NULL DEFAULT 150`.

Revision ID: pack_cobranza_0021
Revises: pack_cobranza_0020
Create Date: 2026-11-29
"""
from __future__ import annotations

from alembic import op

revision = "pack_cobranza_0021"
down_revision = "pack_cobranza_0020"
branch_labels = None
depends_on = None

TABLAS = ("pack_cobranza_visitas", "pack_cobranza_pagos")
COLUMNAS = (
    ("gestor_lat", "DOUBLE PRECISION"),
    ("gestor_lng", "DOUBLE PRECISION"),
    ("precision_m", "DOUBLE PRECISION"),
    ("capturado_en", "TIMESTAMPTZ"),
    ("distancia_m", "DOUBLE PRECISION"),
    ("zona_estado", "TEXT"),
)
ESTADOS = "'en_zona','fuera_de_zona','sin_posicion','sin_referencia'"


def upgrade() -> None:
    # Idempotente por la misma razón que 0020 (`stamp` + subir de nuevo en un test).
    for tabla in TABLAS:
        for col, tipo in COLUMNAS:
            op.execute(f"ALTER TABLE {tabla} ADD COLUMN IF NOT EXISTS {col} {tipo}")
        op.execute(f"ALTER TABLE {tabla} DROP CONSTRAINT IF EXISTS ck_{tabla}_zona_estado")
        op.execute(
            f"ALTER TABLE {tabla} ADD CONSTRAINT ck_{tabla}_zona_estado "
            f"CHECK (zona_estado IS NULL OR zona_estado IN ({ESTADOS}))"
        )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_pack_cobranza_visitas_tenant_zona "
        "ON pack_cobranza_visitas (tenant_id, zona_estado, fecha) WHERE zona_estado = 'fuera_de_zona'"
    )
    op.execute("ALTER TABLE pack_cobranza_cartera_config ADD COLUMN IF NOT EXISTS radio_zona_m INTEGER NOT NULL DEFAULT 150")


def downgrade() -> None:
    op.execute("ALTER TABLE pack_cobranza_cartera_config DROP COLUMN IF EXISTS radio_zona_m")
    op.execute("DROP INDEX IF EXISTS ix_pack_cobranza_visitas_tenant_zona")
    for tabla in TABLAS:
        op.execute(f"ALTER TABLE {tabla} DROP CONSTRAINT IF EXISTS ck_{tabla}_zona_estado")
        for col, _ in reversed(COLUMNAS):
            op.execute(f"ALTER TABLE {tabla} DROP COLUMN IF EXISTS {col}")
