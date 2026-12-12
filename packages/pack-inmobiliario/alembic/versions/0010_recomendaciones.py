"""Recomendaciones: lo que se le mostró al cliente en cada búsqueda, con su puntaje, sus razones y su reacción (HU-INMO-15).

Una tabla de NEGOCIO con RLS forzada: `pack_inmobiliario_recomendaciones` (design.md «Tablas»). Una fila por inmueble
mostrado en una búsqueda (`busquedas`, HU-INMO-14): `posicion`, `score` (0 a 1, numeric(5,4)), `explicacion` (las 2 o 3
razones con los valores del servidor) y, cuando el cliente reacciona, `feedback` (me_interesa / no_me_interesa / visita),
`motivo` y `feedback_at`. De ahí sale «no repetir lo que el cliente descartó» y, en HU-INMO-16, el aprendizaje de preferencias.

- Casi append-only: después de crearla solo cambian `feedback`, `motivo` y `feedback_at` (trigger por fila); DELETE y vaciado
  nunca (invariante 8). Nunca una RULE: `purge_tenant` apaga los triggers con `session_replication_role`.
- `motivo` es texto libre del cliente: la supresión por titular lo anula (`suprimir._recomendaciones`). `explicacion` solo lleva
  valores del servidor y nombres públicos (POI, zona), nunca lo que el cliente escribió; el vínculo con la persona está en
  `busquedas.customer_id`, que la supresión ya anula.
- FK compuestas `(tenant_id, busqueda_id)` y `(tenant_id, inmueble_id)`: una recomendación de otro negocio la impide el esquema.
- Grants `SELECT, INSERT, UPDATE` (sin DELETE ni vaciado); el trigger deja cambiar solo la reacción.

Tabla nueva y vacía: sin reescritura. El downgrade se niega si ya hay recomendaciones.

Revision ID: pack_inmobiliario_0010
Revises: pack_inmobiliario_0009
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "pack_inmobiliario_0010"
# Cuelga de la cabeza vigente de feat/inmoagent al abrir el PR (0009, contratos de HU-INMO-23); si otra HU aterriza antes,
# quien llegue después se re-encadena (test_un_solo_head).
down_revision = "pack_inmobiliario_0009"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
RECOMENDACIONES = "pack_inmobiliario_recomendaciones"
BUSQUEDAS = "pack_inmobiliario_busquedas"
INMUEBLES = "pack_inmobiliario_inmuebles"
FEEDBACKS = ("me_interesa", "no_me_interesa", "visita")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        RECOMENDACIONES,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("busqueda_id", _UUID, nullable=False),
        sa.Column("inmueble_id", _UUID, nullable=False),
        sa.Column("posicion", sa.SmallInteger(), nullable=False),
        sa.Column("score", sa.Numeric(5, 4), nullable=False),
        sa.Column("explicacion", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("feedback", sa.Text(), nullable=True),
        sa.Column("motivo", sa.Text(), nullable=True),
        sa.Column("feedback_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "busqueda_id"],
            [f"{BUSQUEDAS}.tenant_id", f"{BUSQUEDAS}.id"],
            name="fk_pack_inmobiliario_recomendaciones_busqueda",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "inmueble_id"],
            [f"{INMUEBLES}.tenant_id", f"{INMUEBLES}.id"],
            name="fk_pack_inmobiliario_recomendaciones_inmueble",
        ),
        sa.CheckConstraint("score >= 0 AND score <= 1 AND posicion >= 1", name="ck_recomendaciones_cifras"),
        sa.CheckConstraint(
            "feedback IS NULL OR feedback IN (" + ", ".join(f"'{f}'" for f in FEEDBACKS) + ")",
            name="ck_recomendaciones_feedback",
        ),
        sa.CheckConstraint("motivo IS NULL OR char_length(motivo) <= 200", name="ck_recomendaciones_motivo"),
    )
    op.create_index(
        "uq_pack_inmobiliario_recomendaciones_busqueda_inmueble",
        RECOMENDACIONES,
        ["tenant_id", "busqueda_id", "inmueble_id"],
        unique=True,
    )
    # «Lo que el cliente descartó» (se consulta por inmueble y luego se une con la búsqueda para llegar al cliente).
    op.create_index(
        "ix_pack_inmobiliario_recomendaciones_inmueble",
        RECOMENDACIONES,
        ["tenant_id", "inmueble_id", "feedback_at"],
        postgresql_where=sa.text("feedback IS NOT NULL"),
    )
    op.create_index(
        "ix_pack_inmobiliario_recomendaciones_busqueda", RECOMENDACIONES, ["tenant_id", "busqueda_id", "posicion"]
    )

    op.execute(f"ALTER TABLE {RECOMENDACIONES} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {RECOMENDACIONES} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {RECOMENDACIONES} USING (tenant_id = {RLS}) WITH CHECK (tenant_id = {RLS})"
    )
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                REVOKE ALL ON {RECOMENDACIONES} FROM app_runtime;
                GRANT SELECT, INSERT, UPDATE ON {RECOMENDACIONES} TO app_runtime;
            END IF;
        END $do$;
        """
    )
    # Solo la reacción del cliente cambia; nada se borra ni se vacía.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION pack_inmobiliario_recomendaciones_guarda() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            IF TG_OP <> 'UPDATE' THEN
                RAISE EXCEPTION 'la tabla % no admite %', TG_TABLE_NAME, TG_OP
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            IF (to_jsonb(NEW) - ARRAY['feedback', 'motivo', 'feedback_at']) IS DISTINCT FROM
               (to_jsonb(OLD) - ARRAY['feedback', 'motivo', 'feedback_at']) THEN
                RAISE EXCEPTION 'la tabla %: solo cambian feedback, motivo y feedback_at', TG_TABLE_NAME
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        f"""
        CREATE TRIGGER recomendaciones_guarda BEFORE UPDATE OR DELETE ON {RECOMENDACIONES}
        FOR EACH ROW EXECUTE FUNCTION pack_inmobiliario_recomendaciones_guarda()
        """
    )
    op.execute(
        f"""
        CREATE TRIGGER recomendaciones_no_vaciar BEFORE TRUNCATE ON {RECOMENDACIONES}
        FOR EACH STATEMENT EXECUTE FUNCTION pack_inmobiliario_recomendaciones_guarda()
        """
    )


def downgrade() -> None:
    # Sin borrado físico: si ya hay recomendaciones, revertir las destruiría.
    op.execute("SET LOCAL row_security = off")  # el chequeo debe ver todas las filas aunque la RLS esté forzada
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {RECOMENDACIONES}) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0010: hay recomendaciones; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    op.execute(f"DROP TRIGGER IF EXISTS recomendaciones_no_vaciar ON {RECOMENDACIONES}")
    op.execute(f"DROP TRIGGER IF EXISTS recomendaciones_guarda ON {RECOMENDACIONES}")
    op.execute("DROP FUNCTION IF EXISTS pack_inmobiliario_recomendaciones_guarda()")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {RECOMENDACIONES}")
    op.execute(f"ALTER TABLE {RECOMENDACIONES} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {RECOMENDACIONES} DISABLE ROW LEVEL SECURITY")
    op.drop_table(RECOMENDACIONES)
