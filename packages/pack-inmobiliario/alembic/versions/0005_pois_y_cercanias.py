"""Puntos de interés y cercanías precalculadas (ADR-0156 §1, HU-INMO-13).

Dos tablas de NEGOCIO, ambas con RLS forzada:

- `pack_inmobiliario_pois`: colegios, universidades, transporte masivo, supermercados, parques, hospitales y centros
  comerciales. Cada negocio guarda SU copia (los de OpenStreetMap se importan por ciudad, ODbL permite guardar; los
  propios van con `fuente = 'negocio'`). El único `(tenant_id, fuente, fuente_id)` parcial es lo que hace idempotente el
  refresco: el mismo elemento de OSM no se duplica. Lo que OSM ya no trae se marca con `deleted_at`, no se borra.
- `pack_inmobiliario_cercanias`: el POI más cercano de cada categoría por inmueble, dentro del radio máximo de la
  configuración. PK `(tenant_id, inmueble_id, categoria)` (design.md). Es una tabla DERIVADA y sin `deleted_at`: el
  runtime no puede borrar (invariante 8), así que "ya no hay POI cerca" se guarda como una fila con `poi_id` y
  `distancia_m` en NULL (un upsert), y la consulta `distancia_m <= X` la deja fuera sola.

FK compuestas `(tenant_id, x_id) → (tenant_id, id)`. Grants `SELECT, INSERT, UPDATE` sin DELETE. Tablas nuevas y vacías:
sin reescritura ni bloqueos largos. El downgrade se niega si ya hay puntos de interés.

Revision ID: pack_inmobiliario_0005
Revises: pack_inmobiliario_0002
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "pack_inmobiliario_0005"
# Cuelga de la cabeza vigente (0002, supresión del titular); 0003 y 0004 las trae otra HU y se encadenan sobre la cabeza que haya.
down_revision = "pack_inmobiliario_0002"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
INMUEBLES = "pack_inmobiliario_inmuebles"
POIS = "pack_inmobiliario_pois"
CERCANIAS = "pack_inmobiliario_cercanias"

CATEGORIAS = (
    "colegio",
    "universidad",
    "transporte_masivo",
    "supermercado",
    "parque",
    "hospital",
    "centro_comercial",
)


def _lista(valores: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in valores)


def _rls(tabla: str) -> None:
    op.execute(f"ALTER TABLE {tabla} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {tabla} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {tabla} USING (tenant_id = {RLS}) WITH CHECK (tenant_id = {RLS})"
    )
    # Mínimo privilegio: el runtime no borra (invariante 8).
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                REVOKE ALL ON {tabla} FROM app_runtime;
                GRANT SELECT, INSERT, UPDATE ON {tabla} TO app_runtime;
            END IF;
        END $do$;
        """
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # Las extensiones las crea 0001; se repite el IF NOT EXISTS para no depender del orden en una base a medias.
    for extension in ("postgis", "btree_gist", "btree_gin", "pg_trgm"):
        op.execute(f"CREATE EXTENSION IF NOT EXISTS {extension}")

    # ---------------------------------------------------------------- pois
    op.create_table(
        POIS,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("categoria", sa.Text(), nullable=False),
        sa.Column("nombre", sa.Text(), nullable=True),  # OSM no siempre lo trae; el texto «sin nombre» no va en código
        # Nombre sin tildes ni mayúsculas, para buscar «cerca de Unicentro» por trigramas (HU-INMO-12).
        sa.Column("nombre_norm", sa.Text(), nullable=False, server_default=""),
        sa.Column("ciudad", sa.Text(), nullable=True),
        # lat/lng en columnas planas: con RLS forzada `ST_DWithin` no sirve de condición de índice (no es LEAKPROOF),
        # pero la comparación de float8 sí. El rango por latitud acota el recorrido antes de medir la distancia exacta.
        sa.Column("lat", sa.Float(), nullable=False),
        sa.Column("lng", sa.Float(), nullable=False),
        sa.Column("fuente", sa.Text(), nullable=False),
        sa.Column("fuente_id", sa.Text(), nullable=False),
        sa.Column("refrescado_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("custom", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.CheckConstraint(f"categoria IN ({_lista(CATEGORIAS)})", name="ck_pois_categoria"),
        sa.CheckConstraint("fuente IN ('osm', 'negocio')", name="ck_pois_fuente"),
        sa.CheckConstraint("lat BETWEEN -90 AND 90 AND lng BETWEEN -180 AND 180", name="ck_pois_coordenadas"),
    )
    # El punto va por SQL (como `geom` de inmuebles): el modelo no depende de geoalchemy2.
    op.execute(f"ALTER TABLE {POIS} ADD COLUMN geom geography(Point, 4326) NOT NULL")
    op.create_index(
        "uq_pack_inmobiliario_pois_fuente",
        POIS,
        ["tenant_id", "fuente", "fuente_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index("ix_pack_inmobiliario_pois_categoria", POIS, ["tenant_id", "categoria", "lat"])
    op.execute(f"CREATE INDEX ix_pack_inmobiliario_pois_geom ON {POIS} USING gist (tenant_id, geom)")
    op.execute(f"CREATE INDEX ix_pack_inmobiliario_pois_nombre ON {POIS} USING gin (tenant_id, nombre_norm gin_trgm_ops)")
    _rls(POIS)

    # ---------------------------------------------------------------- cercanias
    op.create_table(
        CERCANIAS,
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("inmueble_id", _UUID, nullable=False),
        sa.Column("categoria", sa.Text(), nullable=False),
        # NULL = no hay POI de la categoría dentro del radio máximo (no se borra la fila: invariante 8).
        sa.Column("poi_id", _UUID, nullable=True),
        sa.Column("distancia_m", sa.Integer(), nullable=True),
        sa.Column("conteo_radio", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("calculado_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "inmueble_id", "categoria"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "inmueble_id"],
            [f"{INMUEBLES}.tenant_id", f"{INMUEBLES}.id"],
            name="fk_pack_inmobiliario_cercanias_inmueble",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "poi_id"],
            [f"{POIS}.tenant_id", f"{POIS}.id"],
            name="fk_pack_inmobiliario_cercanias_poi",
        ),
        sa.CheckConstraint(f"categoria IN ({_lista(CATEGORIAS)})", name="ck_cercanias_categoria"),
        sa.CheckConstraint("(poi_id IS NULL) = (distancia_m IS NULL)", name="ck_cercanias_poi_y_distancia"),
        sa.CheckConstraint("distancia_m IS NULL OR distancia_m >= 0", name="ck_cercanias_distancia"),
        sa.CheckConstraint("conteo_radio >= 0", name="ck_cercanias_conteo"),
    )
    op.create_index(
        "ix_pack_inmobiliario_cercanias_categoria", CERCANIAS, ["tenant_id", "categoria", "distancia_m"]
    )
    # Respalda la FK compuesta hacia pois (sin él, comprobarla al retirar o purgar recorre la tabla).
    op.create_index("ix_pack_inmobiliario_cercanias_poi", CERCANIAS, ["tenant_id", "poi_id"])
    _rls(CERCANIAS)


def downgrade() -> None:
    # Sin borrado físico: si ya hay puntos de interés, revertir los destruiría.
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {POIS}) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0005: hay puntos de interés; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    for tabla in (CERCANIAS, POIS):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {tabla}")
        op.execute(f"ALTER TABLE {tabla} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {tabla} DISABLE ROW LEVEL SECURITY")
        op.drop_table(tabla)
