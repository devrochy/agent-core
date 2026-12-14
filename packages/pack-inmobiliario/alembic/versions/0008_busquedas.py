"""Registro de las búsquedas del cliente: `inmo_buscar` deja una fila por búsqueda (ADR-0156, HU-INMO-14).

Una tabla de NEGOCIO, APPEND-ONLY, con RLS forzada: `pack_inmobiliario_busquedas` (design.md «Tablas»). Alimenta los KPI de
la vertical («búsquedas sin resultado», latencia) y, más adelante, el perfil persistente y las recomendaciones (HU-INMO-15/16,
que traen `recomendaciones` y `perfiles_busqueda`; esta HU no los crea).

- `parametros` NUNCA lleva la coordenada cruda del cliente ni el texto libre de su consulta: solo la zona o una celda
  gruesa de 2 decimales (~1 km), y del texto un indicador con su hash. Así el registro no deja un geodato fino de una
  persona (Ley 1581, minimización) aunque se lea en el panel.
- `customer_id`, `conversation_id` y `parametros` son los datos personales: el trigger de 0002
  (`pack_inmobiliario_solo_anonimizar`) deja pasar solo su anonimización (supresión por titular, ADR-0164, HU-INMO-09) y
  un trigger por sentencia rechaza el vaciado. Nunca una RULE: `purge_tenant` apaga triggers con `session_replication_role`.
- Sin `updated_at` ni `deleted_at` (append-only; no hay borrado físico, invariante 8). Grants `SELECT, INSERT, UPDATE`
  (el UPDATE solo lo deja pasar el trigger, para anonimizar).

Tabla nueva y vacía: sin reescritura. El downgrade se niega si ya hay búsquedas.

Revision ID: pack_inmobiliario_0008
Revises: pack_inmobiliario_0007
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "pack_inmobiliario_0008"
# Cuelga de la cabeza vigente de feat/inmoagent al abrir el PR (0007, zonas y geocache de HU-INMO-12);
# si otra HU aterriza antes, quien llegue después se re-encadena (test_un_solo_head).
down_revision = "pack_inmobiliario_0007"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
BUSQUEDAS = "pack_inmobiliario_busquedas"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        BUSQUEDAS,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        # FK lógicas al core (cliente y conversación): se validan al escribir, bajo RLS. Nullable: la supresión las anula.
        sa.Column("customer_id", _UUID, nullable=True),
        sa.Column("conversation_id", _UUID, nullable=True),
        sa.Column("parametros", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("relajaciones", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("total_resultados", sa.Integer(), nullable=False),
        sa.Column("latencia_ms", sa.Integer(), nullable=False),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.CheckConstraint("total_resultados >= 0 AND latencia_ms >= 0", name="ck_busquedas_cifras"),
    )
    op.create_index("ix_pack_inmobiliario_busquedas_fecha", BUSQUEDAS, ["tenant_id", "created_at"])
    # «Búsquedas sin resultado» (KPI): parcial, solo las vacías.
    op.create_index(
        "ix_pack_inmobiliario_busquedas_vacias",
        BUSQUEDAS,
        ["tenant_id", "created_at"],
        postgresql_where=sa.text("total_resultados = 0"),
    )
    op.create_index("ix_pack_inmobiliario_busquedas_cliente", BUSQUEDAS, ["tenant_id", "customer_id"])

    op.execute(f"ALTER TABLE {BUSQUEDAS} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {BUSQUEDAS} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {BUSQUEDAS} USING (tenant_id = {RLS}) WITH CHECK (tenant_id = {RLS})"
    )
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                REVOKE ALL ON {BUSQUEDAS} FROM app_runtime;
                GRANT SELECT, INSERT, UPDATE ON {BUSQUEDAS} TO app_runtime;
            END IF;
        END $do$;
        """
    )
    # Append-only: UPDATE solo para anonimizar lo personal; DELETE y vaciado, nunca.
    op.execute(
        f"""
        CREATE TRIGGER busquedas_solo_anonimizar BEFORE UPDATE OR DELETE ON {BUSQUEDAS}
        FOR EACH ROW EXECUTE FUNCTION pack_inmobiliario_solo_anonimizar('customer_id', 'conversation_id', 'parametros')
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION pack_inmobiliario_busquedas_no_vaciar() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            RAISE EXCEPTION 'la tabla % es append-only: no admite vaciado', TG_TABLE_NAME
                USING ERRCODE = 'integrity_constraint_violation';
        END;
        $$
        """
    )
    op.execute(
        f"""
        CREATE TRIGGER busquedas_no_vaciar BEFORE TRUNCATE ON {BUSQUEDAS}
        FOR EACH STATEMENT EXECUTE FUNCTION pack_inmobiliario_busquedas_no_vaciar()
        """
    )


def downgrade() -> None:
    # Sin borrado físico: si ya hay búsquedas, revertir las destruiría.
    op.execute("SET LOCAL row_security = off")  # el chequeo debe ver todas las filas aunque la RLS esté forzada
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {BUSQUEDAS}) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0008: hay búsquedas; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    op.execute(f"DROP TRIGGER IF EXISTS busquedas_no_vaciar ON {BUSQUEDAS}")
    op.execute(f"DROP TRIGGER IF EXISTS busquedas_solo_anonimizar ON {BUSQUEDAS}")
    op.execute("DROP FUNCTION IF EXISTS pack_inmobiliario_busquedas_no_vaciar()")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {BUSQUEDAS}")
    op.execute(f"ALTER TABLE {BUSQUEDAS} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {BUSQUEDAS} DISABLE ROW LEVEL SECURITY")
    op.drop_table(BUSQUEDAS)
