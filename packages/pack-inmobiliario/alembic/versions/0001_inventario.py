"""Inventario geoespacial del pack inmobiliario (ADR-0156 §1, HU-INMO-10).

Extensiones (sin depender de la migración de calendar) y tres tablas de NEGOCIO:

- `pack_inmobiliario_inmuebles`: la entidad central. `geom geography(Point,4326)` se calcula por trigger desde
  `lat`/`lng` (función `SECURITY INVOKER`, molde de pack-cobranza 0002 pero con el índice GIST compuesto
  `(tenant_id, geom)`); `tsv` es una columna generada (español + `unaccent` inmutable). CHECK de coherencia: un
  inmueble no puede estar publicado (ni reservado, arrendado o vendido) sin el precio que su operación exige.
- `pack_inmobiliario_medios`: fotos, planos y videos; una sola portada viva por inmueble.
- `pack_inmobiliario_asesores`: el administrador del negocio (`tenant_user`) que atiende zonas y operaciones.

Reglas de aislamiento (design.md «Reglas comunes de las tablas del pack»): toda PK (compuesta `(tenant_id, id)`), UNIQUE y EXCLUDE empieza por
`tenant_id`; los únicos de negocio son parciales `WHERE deleted_at IS NULL`; las FK dentro del pack son compuestas
`(tenant_id, x_id) → (tenant_id, id)`; hacia el core (cliente, administrador) son lógicas y las valida el servicio
bajo RLS. RLS habilitada y FORZADA con `nullif`, grants `SELECT, INSERT, UPDATE` (sin DELETE, invariante 8).

`partes` (personas con documento cifrado) se difiere a HU-INMO-18/09: guardar documentos exige antes la supresión por
titular (ADR-0164). `zona_id` y `captacion_id` quedan como uuid sin FK: `zonas` llega con HU-INMO-12 y le añadirá la clave compuesta.

Tablas nuevas y vacías: sin reescritura ni bloqueos largos. El downgrade se niega si ya hay inmuebles.

Revision ID: pack_inmobiliario_0001
Revises:
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

from alembic import op

revision = "pack_inmobiliario_0001"
down_revision = None
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
INMUEBLES = "pack_inmobiliario_inmuebles"
MEDIOS = "pack_inmobiliario_medios"
ASESORES = "pack_inmobiliario_asesores"

ESTADOS_COMERCIALES = (
    "borrador",
    "en_validacion",
    "publicado",
    "reservado",
    "arrendado",
    "vendido",
    "retirado",
)
# Estados en los que el inmueble ya se ofrece o se cerró: exigen el precio de su operación.
_ESTADOS_CON_PRECIO = ("publicado", "reservado", "arrendado", "vendido")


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


def _base() -> list[sa.Column]:  # type: ignore[type-arg]
    return [
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
    ]


def _cola() -> list[sa.Column]:  # type: ignore[type-arg]
    return [
        sa.Column("custom", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
    ]


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")

    # ---------------------------------------------------------------- extensiones
    for extension in ("postgis", "btree_gist", "btree_gin", "pg_trgm", "unaccent"):
        op.execute(f"CREATE EXTENSION IF NOT EXISTS {extension}")
    # `unaccent` es STABLE: no sirve en una columna generada ni en un índice. Esta envoltura la declara IMMUTABLE con
    # el diccionario fijo (patrón estándar). No toca datos de ningún negocio.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION pack_inmobiliario_unaccent(texto text) RETURNS text
        LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT
        AS $$ SELECT public.unaccent('public.unaccent'::regdictionary, texto) $$;
        """
    )

    # ---------------------------------------------------------------- inmuebles
    op.create_table(
        INMUEBLES,
        *_base(),
        sa.Column("codigo", sa.Text(), nullable=False),
        sa.Column("operacion", sa.Text(), nullable=False),
        # `tipo` se valida contra `tipos_inmueble` de la configuración del negocio, no por CHECK (design.md).
        sa.Column("tipo", sa.Text(), nullable=False),
        sa.Column("estado_comercial", sa.Text(), nullable=False, server_default="borrador"),
        sa.Column("estado_fisico", sa.Text(), nullable=True),
        sa.Column("precio_venta", sa.Numeric(14, 2), nullable=True),
        sa.Column("canon_mensual", sa.Numeric(14, 2), nullable=True),
        sa.Column("valor_administracion", sa.Numeric(14, 2), nullable=True),
        sa.Column("moneda", sa.Text(), nullable=False, server_default="COP"),
        sa.Column("habitaciones", sa.SmallInteger(), nullable=True),
        sa.Column("banos", sa.Numeric(3, 1), nullable=True),
        sa.Column("area_construida_m2", sa.Numeric(10, 2), nullable=True),
        sa.Column("area_privada_m2", sa.Numeric(10, 2), nullable=True),
        sa.Column("area_lote_m2", sa.Numeric(12, 2), nullable=True),
        sa.Column("estrato", sa.SmallInteger(), nullable=True),
        sa.Column("parqueaderos", sa.SmallInteger(), nullable=True),
        sa.Column("piso", sa.SmallInteger(), nullable=True),
        sa.Column("antiguedad_anios", sa.SmallInteger(), nullable=True),
        sa.Column("caracteristicas", ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'::text[]")),
        sa.Column("titulo", sa.Text(), nullable=True),
        sa.Column("descripcion", sa.Text(), nullable=True),
        sa.Column("direccion", sa.Text(), nullable=True),
        sa.Column("barrio_texto", sa.Text(), nullable=True),
        sa.Column("zona_id", _UUID, nullable=True),
        sa.Column("ciudad", sa.Text(), nullable=True),
        sa.Column("lat", sa.Float(), nullable=True),
        sa.Column("lng", sa.Float(), nullable=True),
        sa.Column("ubicacion_fuente", sa.Text(), nullable=True),
        sa.Column("ubicacion_precision", sa.Text(), nullable=True),
        sa.Column("ubicacion_confirmada_at", _TS, nullable=True),
        sa.Column("propietario_customer_id", _UUID, nullable=True),
        sa.Column("asesor_admin_id", _UUID, nullable=True),
        sa.Column("captacion_id", _UUID, nullable=True),
        sa.Column("publicado_at", _TS, nullable=True),
        # Quién hizo el último cambio: lo fija la aplicación (nunca una variable de sesión); lo lee el historial de
        # precio de HU-INMO-39.
        sa.Column("actualizado_por", _UUID, nullable=True),
        *_cola(),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.CheckConstraint("operacion IN ('venta', 'arriendo', 'venta_arriendo')", name="ck_inmuebles_operacion"),
        sa.CheckConstraint(f"estado_comercial IN ({_lista(ESTADOS_COMERCIALES)})", name="ck_inmuebles_estado"),
        sa.CheckConstraint(
            "(precio_venta IS NULL OR precio_venta > 0) AND (canon_mensual IS NULL OR canon_mensual > 0)"
            " AND (valor_administracion IS NULL OR valor_administracion >= 0)",
            name="ck_inmuebles_montos_positivos",
        ),
        # Coherencia precio/operación: un inmueble que se ofrece (o ya se cerró) tiene el precio de su operación.
        sa.CheckConstraint(
            f"estado_comercial NOT IN ({_lista(_ESTADOS_CON_PRECIO)})"
            " OR (operacion = 'arriendo' AND canon_mensual IS NOT NULL)"
            " OR (operacion = 'venta' AND precio_venta IS NOT NULL)"
            " OR (operacion = 'venta_arriendo' AND canon_mensual IS NOT NULL AND precio_venta IS NOT NULL)",
            name="ck_inmuebles_precio_coherente",
        ),
        sa.CheckConstraint(
            "(area_construida_m2 IS NULL OR area_construida_m2 > 0)"
            " AND (area_privada_m2 IS NULL OR area_privada_m2 > 0)"
            " AND (area_lote_m2 IS NULL OR area_lote_m2 > 0)",
            name="ck_inmuebles_areas_positivas",
        ),
        sa.CheckConstraint(
            "(habitaciones IS NULL OR habitaciones >= 0) AND (banos IS NULL OR banos >= 0)"
            " AND (parqueaderos IS NULL OR parqueaderos >= 0) AND (antiguedad_anios IS NULL OR antiguedad_anios >= 0)",
            name="ck_inmuebles_conteos",
        ),
        sa.CheckConstraint("estrato IS NULL OR estrato BETWEEN 1 AND 6", name="ck_inmuebles_estrato"),
        sa.CheckConstraint(
            "(lat IS NULL) = (lng IS NULL) AND (lat IS NULL OR (lat BETWEEN -90 AND 90 AND lng BETWEEN -180 AND 180))",
            name="ck_inmuebles_coordenadas",
        ),
    )
    # Columna generada: búsqueda de texto en español sin tildes. No admite NULL en la concatenación: coalesce.
    op.execute(
        f"""
        ALTER TABLE {INMUEBLES} ADD COLUMN tsv tsvector GENERATED ALWAYS AS (
            to_tsvector(
                'spanish'::regconfig,
                pack_inmobiliario_unaccent(
                    coalesce(titulo, '') || ' ' || coalesce(descripcion, '') || ' ' || coalesce(barrio_texto, '')
                )
            )
        ) STORED
        """
    )
    op.execute(f"ALTER TABLE {INMUEBLES} ADD COLUMN geom geography(Point, 4326)")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION pack_inmobiliario_set_geom() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER
        SET search_path = public
        AS $$
        BEGIN
            IF NEW.lat IS NOT NULL AND NEW.lng IS NOT NULL THEN
                NEW.geom := ST_SetSRID(ST_MakePoint(NEW.lng, NEW.lat), 4326)::geography;
            ELSE
                NEW.geom := NULL;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        f"CREATE TRIGGER pack_inmobiliario_inmuebles_geom BEFORE INSERT OR UPDATE OF lat, lng ON {INMUEBLES} "
        "FOR EACH ROW EXECUTE FUNCTION pack_inmobiliario_set_geom()"
    )
    op.create_index(
        "uq_pack_inmobiliario_inmuebles_codigo",
        INMUEBLES,
        ["tenant_id", "codigo"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index(
        "ix_pack_inmobiliario_inmuebles_estado",
        INMUEBLES,
        ["tenant_id", "estado_comercial", "operacion", "tipo"],
    )
    op.create_index(
        "ix_pack_inmobiliario_inmuebles_canon",
        INMUEBLES,
        ["tenant_id", "canon_mensual"],
        postgresql_where=sa.text("estado_comercial = 'publicado' AND deleted_at IS NULL"),
    )
    op.create_index(
        "ix_pack_inmobiliario_inmuebles_venta",
        INMUEBLES,
        ["tenant_id", "precio_venta"],
        postgresql_where=sa.text("estado_comercial = 'publicado' AND deleted_at IS NULL"),
    )
    op.create_index(
        "ix_pack_inmobiliario_inmuebles_asesor", INMUEBLES, ["tenant_id", "asesor_admin_id", "estado_comercial"]
    )
    op.execute(f"CREATE INDEX ix_pack_inmobiliario_inmuebles_geom ON {INMUEBLES} USING gist (tenant_id, geom)")
    op.execute(f"CREATE INDEX ix_pack_inmobiliario_inmuebles_tsv ON {INMUEBLES} USING gin (tenant_id, tsv)")
    op.execute(
        f"CREATE INDEX ix_pack_inmobiliario_inmuebles_caracteristicas ON {INMUEBLES} USING gin (tenant_id, caracteristicas)"
    )
    _rls(INMUEBLES)

    # ---------------------------------------------------------------- medios
    op.create_table(
        MEDIOS,
        *_base(),
        sa.Column("inmueble_id", _UUID, nullable=False),
        sa.Column("tipo", sa.Text(), nullable=False),
        # Archivos con `core.almacenamiento` bajo TENANTS_ROOT/<slug>/inmuebles/<id>/ (ADR-0156 §10).
        sa.Column("storage_key", sa.Text(), nullable=False),
        sa.Column("orden", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("es_portada", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("origen", sa.Text(), nullable=False, server_default="panel"),
        *_cola(),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "inmueble_id"],
            [f"{INMUEBLES}.tenant_id", f"{INMUEBLES}.id"],
            name="fk_pack_inmobiliario_medios_inmueble",
        ),
        sa.CheckConstraint("tipo IN ('foto', 'plano', 'video_url')", name="ck_medios_tipo"),
    )
    op.create_index("ix_pack_inmobiliario_medios_orden", MEDIOS, ["tenant_id", "inmueble_id", "orden"])
    op.create_index(
        "uq_pack_inmobiliario_medios_portada",
        MEDIOS,
        ["tenant_id", "inmueble_id"],
        unique=True,
        postgresql_where=sa.text("es_portada AND deleted_at IS NULL"),
    )
    _rls(MEDIOS)

    # ---------------------------------------------------------------- asesores
    op.create_table(
        ASESORES,
        *_base(),
        # `admin_id` es un administrador del negocio (`tenant_user`): FK lógica que valida el servicio. La misma
        # persona puede ser asesor en dos inmobiliarias: el único empieza por `tenant_id`.
        sa.Column("admin_id", _UUID, nullable=False),
        sa.Column("zonas", ARRAY(_UUID), nullable=False, server_default=sa.text("'{}'::uuid[]")),
        sa.Column("operaciones", ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'::text[]")),
        sa.Column("activo", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("orden_rotacion", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ultimo_asignado_at", _TS, nullable=True),
        *_cola(),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.CheckConstraint(
            "operaciones <@ ARRAY['venta', 'arriendo', 'captacion']::text[]", name="ck_asesores_operaciones"
        ),
    )
    op.create_index(
        "uq_pack_inmobiliario_asesores_admin",
        ASESORES,
        ["tenant_id", "admin_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index("ix_pack_inmobiliario_asesores_rotacion", ASESORES, ["tenant_id", "activo", "orden_rotacion"])
    _rls(ASESORES)


def downgrade() -> None:
    # Sin borrado físico: si ya hay inventario, revertir lo destruiría.
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {INMUEBLES}) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0001: hay inmuebles; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    for tabla in (ASESORES, MEDIOS, INMUEBLES):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {tabla}")
        op.execute(f"ALTER TABLE {tabla} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {tabla} DISABLE ROW LEVEL SECURITY")
        op.drop_table(tabla)
    op.execute("DROP FUNCTION IF EXISTS pack_inmobiliario_set_geom()")
    op.execute("DROP FUNCTION IF EXISTS pack_inmobiliario_unaccent(text)")
