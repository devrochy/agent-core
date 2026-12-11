"""Zonas por negocio y caché de geocodificación (ADR-0156 §2 y §3, HU-INMO-12).

Dos tablas de NEGOCIO, ambas con RLS forzada:

- `pack_inmobiliario_zonas`: barrios, localidades y municipios como multipolígonos. Cada negocio guarda SU copia (las de
  OpenStreetMap se importan por ciudad; las del negocio van con `fuente = 'negocio'`). Una zona puede colgar de otra
  (`padre_id`, FK compuesta) para «Chapinero» → «Chapinero Alto». `nombre_norm` va con índice de trigramas para buscar
  «en Chapinero» sin tildes ni mayúsculas.
- `pack_inmobiliario_geocache`: lo que respondió el geocodificador. La consulta NO se guarda en claro: `consulta_hmac` es
  el HMAC de la consulta normalizada con una llave derivada por negocio (la dirección es dato personal). Nunca se
  comparte entre negocios. Al vencer `expira_at` (según la licencia del proveedor) se anulan las coordenadas y se marca
  `deleted_at`; no hay DELETE (invariante 8).

También cierra la promesa de 0001: `inmuebles.zona_id` pasa a tener la FK compuesta hacia `zonas`, y un trigger
`SECURITY INVOKER` la calcula con `ST_Contains` cuando el inmueble trae coordenadas nuevas (la zona más específica:
barrio antes que localidad antes que municipio, y a igual tipo la de menor área).

Tablas nuevas y vacías: sin reescritura. La FK se añade `NOT VALID` y se valida aparte (el inventario de un negocio es de
unos 10⁴ inmuebles). El downgrade se niega si ya hay zonas o consultas guardadas.

Revision ID: pack_inmobiliario_0006
Revises: pack_inmobiliario_0004
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

from alembic import op

revision = "pack_inmobiliario_0006"
# Cuelga de la cabeza vigente de feat/inmoagent al abrir el PR (0004, captaciones de HU-INMO-11, que a su vez sigue a la 0005);
# si otra HU aterriza antes, quien llegue después se re-encadena (test_un_solo_head).
down_revision = "pack_inmobiliario_0004"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
INMUEBLES = "pack_inmobiliario_inmuebles"
ZONAS = "pack_inmobiliario_zonas"
GEOCACHE = "pack_inmobiliario_geocache"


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
    for extension in ("postgis", "btree_gist", "btree_gin", "pg_trgm"):
        op.execute(f"CREATE EXTENSION IF NOT EXISTS {extension}")

    # ---------------------------------------------------------------- zonas
    op.create_table(
        ZONAS,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("nombre", sa.Text(), nullable=False),
        sa.Column("nombre_norm", sa.Text(), nullable=False),
        sa.Column("alias", ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'::text[]")),
        sa.Column("tipo", sa.Text(), nullable=False),
        sa.Column("contexto", sa.Text(), nullable=False, server_default="urbano"),
        sa.Column("ciudad", sa.Text(), nullable=True),
        sa.Column("padre_id", _UUID, nullable=True),
        sa.Column("fuente", sa.Text(), nullable=False),
        sa.Column("fuente_id", sa.Text(), nullable=False),
        sa.Column("refrescado_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("custom", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "padre_id"], [f"{ZONAS}.tenant_id", f"{ZONAS}.id"], name="fk_pack_inmobiliario_zonas_padre"
        ),
        sa.CheckConstraint("tipo IN ('barrio', 'localidad', 'municipio', 'sector')", name="ck_zonas_tipo"),
        sa.CheckConstraint("contexto IN ('urbano', 'suburbano', 'rural')", name="ck_zonas_contexto"),
        sa.CheckConstraint("fuente IN ('osm', 'negocio')", name="ck_zonas_fuente"),
        sa.CheckConstraint("padre_id IS NULL OR padre_id <> id", name="ck_zonas_padre_distinto"),
    )
    op.execute(f"ALTER TABLE {ZONAS} ADD COLUMN geom geometry(MultiPolygon, 4326) NOT NULL")
    op.execute(f"ALTER TABLE {ZONAS} ADD COLUMN centroide geometry(Point, 4326) NOT NULL")
    op.create_index(
        "uq_pack_inmobiliario_zonas_fuente",
        ZONAS,
        ["tenant_id", "fuente", "fuente_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.execute(f"CREATE INDEX ix_pack_inmobiliario_zonas_geom ON {ZONAS} USING gist (tenant_id, geom)")
    op.execute(f"CREATE INDEX ix_pack_inmobiliario_zonas_nombre ON {ZONAS} USING gin (tenant_id, nombre_norm gin_trgm_ops)")
    # Respalda la FK compuesta del padre (sin él, retirar o purgar una zona recorre la tabla).
    op.create_index("ix_pack_inmobiliario_zonas_padre", ZONAS, ["tenant_id", "padre_id"])
    _rls(ZONAS)

    # ---------------------------------------------------------------- geocache
    op.create_table(
        GEOCACHE,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        # HMAC-SHA256 (hex) de la consulta normalizada con una llave derivada por negocio: el texto no se guarda.
        sa.Column("consulta_hmac", sa.Text(), nullable=False),
        sa.Column("sesgo_ciudad", sa.Text(), nullable=False, server_default=""),
        sa.Column("proveedor", sa.Text(), nullable=False),
        # Lista de candidatos (nombre, lat, lng, precisión). Al vencer se vacía: `[]`.
        sa.Column("candidatos", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("expira_at", _TS, nullable=False),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
    )
    op.create_index(
        "uq_pack_inmobiliario_geocache_consulta",
        GEOCACHE,
        ["tenant_id", "proveedor", "consulta_hmac", "sesgo_ciudad"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    # El cron de vencimiento recorre lo vigente que ya pasó su fecha.
    op.create_index(
        "ix_pack_inmobiliario_geocache_expira",
        GEOCACHE,
        ["tenant_id", "expira_at"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    _rls(GEOCACHE)

    # ---------------------------------------------------------------- inmuebles.zona_id
    op.create_index("ix_pack_inmobiliario_inmuebles_zona", INMUEBLES, ["tenant_id", "zona_id"])
    op.execute(
        f"ALTER TABLE {INMUEBLES} ADD CONSTRAINT fk_pack_inmobiliario_inmuebles_zona "
        f"FOREIGN KEY (tenant_id, zona_id) REFERENCES {ZONAS} (tenant_id, id) NOT VALID"
    )
    op.execute(f"ALTER TABLE {INMUEBLES} VALIDATE CONSTRAINT fk_pack_inmobiliario_inmuebles_zona")

    # La zona más específica que contiene el punto. SECURITY INVOKER: corre con la RLS de quien llama.
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION pack_inmobiliario_zona_de(p_tenant uuid, p_lng double precision, p_lat double precision)
        RETURNS uuid LANGUAGE sql STABLE SECURITY INVOKER SET search_path = public, pg_temp AS $fn$
            SELECT z.id FROM {ZONAS} z
            WHERE z.tenant_id = p_tenant AND z.deleted_at IS NULL
              AND ST_Contains(z.geom, ST_SetSRID(ST_MakePoint(p_lng, p_lat), 4326))
            ORDER BY CASE z.tipo WHEN 'barrio' THEN 1 WHEN 'sector' THEN 2 WHEN 'localidad' THEN 3 ELSE 4 END,
                     ST_Area(z.geom::geography), z.id
            LIMIT 1
        $fn$
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION pack_inmobiliario_set_zona() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = public, pg_temp AS $fn$
        BEGIN
            IF NEW.lat IS NULL OR NEW.lng IS NULL THEN
                RETURN NEW;
            END IF;
            IF TG_OP = 'INSERT' THEN
                -- Una zona fijada a mano (panel) manda sobre la calculada.
                IF NEW.zona_id IS NULL THEN
                    NEW.zona_id := pack_inmobiliario_zona_de(NEW.tenant_id, NEW.lng, NEW.lat);
                END IF;
            ELSIF (NEW.lat IS DISTINCT FROM OLD.lat OR NEW.lng IS DISTINCT FROM OLD.lng)
                  AND NEW.zona_id IS NOT DISTINCT FROM OLD.zona_id THEN
                NEW.zona_id := pack_inmobiliario_zona_de(NEW.tenant_id, NEW.lng, NEW.lat);
            END IF;
            RETURN NEW;
        END
        $fn$
        """
    )
    # Orden alfabético de los BEFORE: `..._zona` va después de `..._geom`, que no le hace falta (usa lat/lng).
    op.execute(
        f"CREATE TRIGGER pack_inmobiliario_inmuebles_zona BEFORE INSERT OR UPDATE OF lat, lng ON {INMUEBLES} "
        "FOR EACH ROW EXECUTE FUNCTION pack_inmobiliario_set_zona()"
    )


def downgrade() -> None:
    # Sin borrado físico: si ya hay zonas o consultas guardadas, revertir las destruiría.
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {ZONAS}) OR EXISTS (SELECT 1 FROM {GEOCACHE}) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0006: hay zonas o geocache; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    op.execute(f"DROP TRIGGER IF EXISTS pack_inmobiliario_inmuebles_zona ON {INMUEBLES}")
    op.execute("DROP FUNCTION IF EXISTS pack_inmobiliario_set_zona()")
    op.execute("DROP FUNCTION IF EXISTS pack_inmobiliario_zona_de(uuid, double precision, double precision)")
    op.execute(f"ALTER TABLE {INMUEBLES} DROP CONSTRAINT IF EXISTS fk_pack_inmobiliario_inmuebles_zona")
    op.drop_index("ix_pack_inmobiliario_inmuebles_zona", table_name=INMUEBLES)
    for tabla in (GEOCACHE, ZONAS):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {tabla}")
        op.execute(f"ALTER TABLE {tabla} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {tabla} DISABLE ROW LEVEL SECURITY")
        op.drop_table(tabla)
