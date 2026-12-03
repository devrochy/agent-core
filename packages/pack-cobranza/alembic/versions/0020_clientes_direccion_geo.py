"""Dirección del cliente y estado de geocodificación (HU-COB-01, SPEC-56).

`Cliente` solo guardaba `lat`/`lng`. Se agrega la dirección en texto del negocio y del
domicilio y el estado de la geocodificación (`sin_direccion`, `pendiente`, `ubicado`,
`sin_ubicar`, `manual`). Columnas aditivas con default constante; los clientes que ya
tienen coordenadas quedan `manual` para no volver a geocodificarlos.

Revision ID: pack_cobranza_0020
Revises: pack_cobranza_0019
Create Date: 2026-11-29
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "pack_cobranza_0020"
down_revision = "pack_cobranza_0019"
branch_labels = None
depends_on = None

TABLA = "pack_cobranza_clientes"
_PUEDE_SALTAR_RLS = "select rolsuper or rolbypassrls from pg_roles where rolname = current_user"


def upgrade() -> None:
    # Idempotente: `test_pack_cobranza_0018` hace `stamp` a 0017 y vuelve a subir sobre un
    # esquema que ya tiene estas columnas.
    for col, tipo in (
        ("direccion_negocio", "TEXT"),
        ("direccion_domicilio", "TEXT"),
        ("geo_estado", "TEXT NOT NULL DEFAULT 'sin_direccion'"),
        ("geo_motivo", "TEXT"),
        ("geo_precision", "TEXT"),
        ("geo_proveedor", "TEXT"),
        ("geo_en", "TIMESTAMPTZ"),
    ):
        op.execute(f"ALTER TABLE {TABLA} ADD COLUMN IF NOT EXISTS {col} {tipo}")
    op.execute(f"ALTER TABLE {TABLA} DROP CONSTRAINT IF EXISTS ck_pack_cobranza_clientes_geo_estado")
    op.execute(
        f"ALTER TABLE {TABLA} ADD CONSTRAINT ck_pack_cobranza_clientes_geo_estado "
        "CHECK (geo_estado IN ('sin_direccion','pendiente','ubicado','sin_ubicar','manual'))"
    )
    # La tabla tiene RLS forzada: sin BYPASSRLS el UPDATE tocaría 0 filas en silencio.
    if not op.get_bind().execute(sa.text(_PUEDE_SALTAR_RLS)).scalar():
        raise RuntimeError("0020: el rol de migraciones no puede saltar la RLS de clientes; usa el dueño.")
    op.execute(
        f"UPDATE {TABLA} SET geo_estado = 'manual', geo_proveedor = 'manual' "
        "WHERE lat IS NOT NULL AND lng IS NOT NULL AND geo_estado = 'sin_direccion'"
    )


def downgrade() -> None:
    op.execute(f"ALTER TABLE {TABLA} DROP CONSTRAINT IF EXISTS ck_pack_cobranza_clientes_geo_estado")
    for col in (
        "geo_en",
        "geo_proveedor",
        "geo_precision",
        "geo_motivo",
        "geo_estado",
        "direccion_domicilio",
        "direccion_negocio",
    ):
        op.execute(f"ALTER TABLE {TABLA} DROP COLUMN IF EXISTS {col}")
