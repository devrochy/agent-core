"""Perfil de búsqueda persistente del cliente (HU-INMO-16, ADR-0156, design.md «Tablas»).

Una tabla de NEGOCIO con RLS forzada: `pack_inmobiliario_perfiles_busqueda`. Guarda lo que el cliente busca (operación, tipos,
presupuesto, habitaciones, características, cercanías, zona) para retomarlo cuando vuelve («¿tienes algo nuevo?») y, en
`implicitas`, los pesos que el servidor aprendió de sus «no me interesa» (solo sobre atributos del inmueble, con tope).

- Un perfil ACTIVO por `(tenant_id, customer_id, operacion)`: índice único parcial (`estado = 'activo' AND deleted_at IS NULL`).
- **Sin coordenada cruda.** El pin del cliente nunca se guarda: solo la zona (`zonas`) o la celda gruesa de 2 decimales
  (`celda_lat`, `celda_lng`, ~1 km) y el nombre del lugar cuando es PÚBLICO (zona o punto de interés, `lugar_nombre`). Es la
  misma regla de `busquedas.parametros`. El texto libre de la consulta tampoco se guarda.
- Tabla mutable (se actualiza en cada búsqueda): no lleva el trigger de solo-anonimizar. La supresión por titular (ADR-0164,
  HU-INMO-09) la retira con borrado lógico y anula lo personal (`suprimir._perfiles`); nada se borra físicamente (invariante 8).
- Grants `SELECT, INSERT, UPDATE` (sin DELETE).

Tabla nueva y vacía: sin reescritura. El downgrade se niega si ya hay perfiles.

Revision ID: pack_inmobiliario_0013
Revises: pack_inmobiliario_0012
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

from alembic import op

revision = "pack_inmobiliario_0013"
# Cuelga de la cabeza vigente de feat/inmoagent al abrir el PR (0012, mora e incremento de HU-INMO-24); si otra HU aterriza
# antes, quien llegue después se re-encadena (test_un_solo_head).
down_revision = "pack_inmobiliario_0012"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
_TEXTOS = ARRAY(sa.Text())
PERFILES = "pack_inmobiliario_perfiles_busqueda"
ESTADOS = ("activo", "pausado", "cerrado")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        PERFILES,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        # UUID lógico al core (`customers`): nullable porque la supresión por titular lo anula.
        sa.Column("customer_id", _UUID, nullable=True),
        sa.Column("operacion", sa.Text(), nullable=False),
        sa.Column("tipos", _TEXTOS, nullable=False, server_default=sa.text("'{}'::text[]")),
        sa.Column("precio_min", sa.Numeric(14, 2), nullable=True),
        sa.Column("precio_max", sa.Numeric(14, 2), nullable=True),
        sa.Column("habitaciones_min", sa.SmallInteger(), nullable=True),
        sa.Column("banos_min", sa.Numeric(4, 1), nullable=True),
        sa.Column("area_min", sa.Numeric(10, 2), nullable=True),
        sa.Column("area_max", sa.Numeric(10, 2), nullable=True),
        sa.Column("caracteristicas_req", _TEXTOS, nullable=False, server_default=sa.text("'{}'::text[]")),
        sa.Column("caracteristicas_des", _TEXTOS, nullable=False, server_default=sa.text("'{}'::text[]")),
        sa.Column("indispensables", _TEXTOS, nullable=False, server_default=sa.text("'{}'::text[]")),
        sa.Column("zonas", ARRAY(_UUID), nullable=False, server_default=sa.text("'{}'::uuid[]")),
        sa.Column("celda_lat", sa.Numeric(6, 2), nullable=True),
        sa.Column("celda_lng", sa.Numeric(6, 2), nullable=True),
        sa.Column("lugar_nombre", sa.Text(), nullable=True),
        sa.Column("lugar_fuente", sa.Text(), nullable=True),
        sa.Column("radio_m", sa.Integer(), nullable=True),
        sa.Column("radio_min_m", sa.Integer(), nullable=True),
        sa.Column("cercanias", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("implicitas", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        # El consentimiento y los envíos de alertas llegan con HU-INMO-22 y HU-CHAN-03: aquí solo la marca, en falso.
        sa.Column("alertas_activas", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("estado", sa.Text(), nullable=False, server_default="activo"),
        sa.Column("ultima_busqueda_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.CheckConstraint("operacion IN ('venta', 'arriendo')", name="ck_perfiles_busqueda_operacion"),
        sa.CheckConstraint(
            "estado IN (" + ", ".join(f"'{e}'" for e in ESTADOS) + ")", name="ck_perfiles_busqueda_estado"
        ),
        sa.CheckConstraint(
            "(celda_lat IS NULL) = (celda_lng IS NULL)", name="ck_perfiles_busqueda_celda_completa"
        ),
        sa.CheckConstraint(
            "precio_min IS NULL OR precio_max IS NULL OR precio_min <= precio_max", name="ck_perfiles_busqueda_precio"
        ),
    )
    # Un perfil activo por cliente y operación (design.md «Tablas»).
    op.create_index(
        "uq_pack_inmobiliario_perfiles_busqueda_activo",
        PERFILES,
        ["tenant_id", "customer_id", "operacion"],
        unique=True,
        postgresql_where=sa.text("estado = 'activo' AND deleted_at IS NULL"),
    )
    # Búsqueda por cliente (supresión, resumen) y barrido de perfiles activos por antigüedad (cierre por inactividad, alertas).
    op.create_index("ix_pack_inmobiliario_perfiles_busqueda_cliente", PERFILES, ["tenant_id", "customer_id"])
    op.create_index(
        "ix_pack_inmobiliario_perfiles_busqueda_actividad",
        PERFILES,
        ["tenant_id", "estado", "ultima_busqueda_at"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    # btree_gin ya lo creó 0001 (también usado por el índice de características de inmuebles).
    op.execute(
        f"CREATE INDEX ix_pack_inmobiliario_perfiles_busqueda_tipos ON {PERFILES} USING gin (tenant_id, tipos)"
    )

    op.execute(f"ALTER TABLE {PERFILES} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {PERFILES} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {PERFILES} USING (tenant_id = {RLS}) WITH CHECK (tenant_id = {RLS})")
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                REVOKE ALL ON {PERFILES} FROM app_runtime;
                GRANT SELECT, INSERT, UPDATE ON {PERFILES} TO app_runtime;
            END IF;
        END $do$;
        """
    )


def downgrade() -> None:
    # Sin borrado físico: si ya hay perfiles, revertir los destruiría.
    op.execute("SET LOCAL row_security = off")  # el chequeo debe ver todas las filas aunque la RLS esté forzada
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {PERFILES}) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0013: hay perfiles de búsqueda; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {PERFILES}")
    op.execute(f"ALTER TABLE {PERFILES} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {PERFILES} DISABLE ROW LEVEL SECURITY")
    op.drop_table(PERFILES)
