"""Precio sugerido por comparables (CMA): cálculos, sus comparables y el cierre real de un inmueble (HU-INMO-33, ADR-0162).

Dos tablas de NEGOCIO, APPEND-ONLY, con RLS forzada, más dos columnas en `pack_inmobiliario_inmuebles`:

- `pack_inmobiliario_cma_calculos`: una fila por cálculo, de una captación O de un inmueble (CHECK `num_nonnulls = 1`), con la
  operación, los parámetros usados, una FOTO de los atributos del sujeto (sin dirección, coordenadas ni propietario), el rango
  (bajo, medio, alto), el número de comparables, la dispersión y la confianza. Sin datos suficientes el rango queda en NULL.
  `informe_storage_key` (el PDF del informe) es lo único que se actualiza después; queda en NULL hasta que exista el informe.
- `pack_inmobiliario_cma_comparables`: los inmuebles que sustentan un cálculo, con su puntaje y sus ajustes. La FK compuesta
  `(tenant_id, inmueble_id)` hace que un comparable de otro negocio lo impida el esquema, no el código.
- `inmuebles.precio_cierre` y `inmuebles.cerrado_at`: el precio real al pasar a arrendado o vendido (opcional); los cierres
  alimentan los comparables junto con los publicados.

Sin DELETE (invariante 8): grants `SELECT, INSERT, UPDATE`. El UPDATE de `cma_calculos` lo deja pasar un trigger solo para
`informe_storage_key`; `cma_comparables` no admite ninguno (el trigger genérico de 0002 sin columnas personales). Nunca una
RULE: `purge_tenant` apaga triggers con `session_replication_role`. Tablas nuevas y vacías: sin reescritura; las columnas de
`inmuebles` son NULL sin default (sin reescritura) y su CHECK se agrega NOT VALID y se valida aparte.

El downgrade se niega si ya hay cálculos o cierres registrados.

Revision ID: pack_inmobiliario_0011
Revises: pack_inmobiliario_0010
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "pack_inmobiliario_0011"
# Cuelga de la cabeza vigente de feat/inmoagent al abrir el PR (0010, recomendaciones de HU-INMO-15); si otra HU aterriza antes,
# quien llegue después se re-encadena (test_un_solo_head).
down_revision = "pack_inmobiliario_0010"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
INMUEBLES = "pack_inmobiliario_inmuebles"
CAPTACIONES = "pack_inmobiliario_captaciones"
CALCULOS = "pack_inmobiliario_cma_calculos"
COMPARABLES = "pack_inmobiliario_cma_comparables"
OPERACIONES = ("venta", "arriendo")
CONFIANZAS = ("alta", "media", "baja")


def _lista(valores: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in valores)


def _rls(tabla: str) -> None:
    op.execute(f"ALTER TABLE {tabla} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {tabla} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {tabla} USING (tenant_id = {RLS}) WITH CHECK (tenant_id = {RLS})"
    )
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


def _no_vaciar(tabla: str) -> None:
    op.execute(
        f"""
        CREATE TRIGGER {tabla.removeprefix("pack_inmobiliario_")}_no_vaciar BEFORE TRUNCATE ON {tabla}
        FOR EACH STATEMENT EXECUTE FUNCTION pack_inmobiliario_cma_no_vaciar()
        """
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")

    # Cierre real del inmueble (opcional): NULL sin default, sin reescritura.
    op.execute(f"ALTER TABLE {INMUEBLES} ADD COLUMN precio_cierre numeric(14,2)")
    op.execute(f"ALTER TABLE {INMUEBLES} ADD COLUMN cerrado_at timestamptz")
    op.execute(
        f"ALTER TABLE {INMUEBLES} ADD CONSTRAINT ck_pack_inmobiliario_inmuebles_cierre "
        "CHECK (precio_cierre IS NULL OR precio_cierre > 0) NOT VALID"
    )
    op.execute(f"ALTER TABLE {INMUEBLES} VALIDATE CONSTRAINT ck_pack_inmobiliario_inmuebles_cierre")

    op.create_table(
        CALCULOS,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("captacion_id", _UUID, nullable=True),
        sa.Column("inmueble_id", _UUID, nullable=True),
        sa.Column("operacion", sa.Text(), nullable=False),
        sa.Column("parametros", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("atributos_usados", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("rango_bajo", sa.Numeric(14, 2), nullable=True),
        sa.Column("rango_medio", sa.Numeric(14, 2), nullable=True),
        sa.Column("rango_alto", sa.Numeric(14, 2), nullable=True),
        sa.Column("n_comparables", sa.Integer(), nullable=False),
        sa.Column("dispersion", sa.Numeric(8, 4), nullable=True),
        sa.Column("confianza", sa.Text(), nullable=True),
        sa.Column("informe_storage_key", sa.Text(), nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "captacion_id"], [f"{CAPTACIONES}.tenant_id", f"{CAPTACIONES}.id"], name="fk_cma_calculos_captacion"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "inmueble_id"], [f"{INMUEBLES}.tenant_id", f"{INMUEBLES}.id"], name="fk_cma_calculos_inmueble"
        ),
        sa.CheckConstraint("num_nonnulls(captacion_id, inmueble_id) = 1", name="ck_cma_calculos_sujeto"),
        sa.CheckConstraint(f"operacion IN ({_lista(OPERACIONES)})", name="ck_cma_calculos_operacion"),
        sa.CheckConstraint(f"confianza IS NULL OR confianza IN ({_lista(CONFIANZAS)})", name="ck_cma_calculos_confianza"),
        sa.CheckConstraint("n_comparables >= 0", name="ck_cma_calculos_n"),
        sa.CheckConstraint(
            "(rango_bajo IS NULL) = (rango_medio IS NULL) AND (rango_medio IS NULL) = (rango_alto IS NULL) "
            "AND (rango_bajo IS NULL OR (rango_bajo <= rango_medio AND rango_medio <= rango_alto))",
            name="ck_cma_calculos_rango",
        ),
    )
    op.create_index("ix_pack_inmobiliario_cma_calculos_captacion", CALCULOS, ["tenant_id", "captacion_id", "created_at"])
    op.create_index("ix_pack_inmobiliario_cma_calculos_inmueble", CALCULOS, ["tenant_id", "inmueble_id", "created_at"])

    op.create_table(
        COMPARABLES,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("cma_id", _UUID, nullable=False),
        sa.Column("inmueble_id", _UUID, nullable=False),
        sa.Column("puntaje", sa.Numeric(5, 2), nullable=False),
        sa.Column("ajustes", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(["tenant_id", "cma_id"], [f"{CALCULOS}.tenant_id", f"{CALCULOS}.id"], name="fk_cma_comparables_cma"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "inmueble_id"], [f"{INMUEBLES}.tenant_id", f"{INMUEBLES}.id"], name="fk_cma_comparables_inmueble"
        ),
        sa.CheckConstraint("puntaje >= 0 AND puntaje <= 100", name="ck_cma_comparables_puntaje"),
    )
    op.create_index("ux_pack_inmobiliario_cma_comparables_par", COMPARABLES, ["tenant_id", "cma_id", "inmueble_id"], unique=True)
    op.create_index("ix_pack_inmobiliario_cma_comparables_inmueble", COMPARABLES, ["tenant_id", "inmueble_id"])

    for tabla in (CALCULOS, COMPARABLES):
        _rls(tabla)

    op.execute(
        """
        CREATE OR REPLACE FUNCTION pack_inmobiliario_cma_no_vaciar() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            RAISE EXCEPTION 'la tabla % es append-only: no admite vaciado', TG_TABLE_NAME
                USING ERRCODE = 'integrity_constraint_violation';
        END;
        $$
        """
    )
    # Un cálculo solo cambia al guardarse su informe: `informe_storage_key` pasa de NULL a una llave; DELETE nunca.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION pack_inmobiliario_cma_calculos_solo_informe() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            IF TG_OP <> 'UPDATE' THEN
                RAISE EXCEPTION 'la tabla % es append-only: no admite %', TG_TABLE_NAME, TG_OP
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            IF OLD.informe_storage_key IS NOT NULL AND NEW.informe_storage_key IS DISTINCT FROM OLD.informe_storage_key THEN
                RAISE EXCEPTION 'la tabla % es append-only: el informe ya guardado no se cambia', TG_TABLE_NAME
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            IF (to_jsonb(NEW) - 'informe_storage_key') IS DISTINCT FROM (to_jsonb(OLD) - 'informe_storage_key') THEN
                RAISE EXCEPTION 'la tabla % es append-only: solo se actualiza informe_storage_key', TG_TABLE_NAME
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        f"""
        CREATE TRIGGER cma_calculos_solo_informe BEFORE UPDATE OR DELETE ON {CALCULOS}
        FOR EACH ROW EXECUTE FUNCTION pack_inmobiliario_cma_calculos_solo_informe()
        """
    )
    # Sin columnas personales ni mutables: ningún UPDATE ni DELETE pasa (ver 0002).
    op.execute(
        f"""
        CREATE TRIGGER cma_comparables_inmutable BEFORE UPDATE OR DELETE ON {COMPARABLES}
        FOR EACH ROW EXECUTE FUNCTION pack_inmobiliario_solo_anonimizar()
        """
    )
    for tabla in (CALCULOS, COMPARABLES):
        _no_vaciar(tabla)


def downgrade() -> None:
    # Sin borrado físico: si ya hay cálculos o cierres, revertir los destruiría.
    op.execute("SET LOCAL row_security = off")  # el chequeo debe ver todas las filas aunque la RLS esté forzada
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {CALCULOS})
               OR EXISTS (SELECT 1 FROM {INMUEBLES} WHERE precio_cierre IS NOT NULL OR cerrado_at IS NOT NULL) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0011: hay cálculos de precio sugerido o cierres; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    for tabla in (COMPARABLES, CALCULOS):
        op.execute(f"DROP TRIGGER IF EXISTS {tabla.removeprefix('pack_inmobiliario_')}_no_vaciar ON {tabla}")
    op.execute(f"DROP TRIGGER IF EXISTS cma_comparables_inmutable ON {COMPARABLES}")
    op.execute(f"DROP TRIGGER IF EXISTS cma_calculos_solo_informe ON {CALCULOS}")
    op.execute("DROP FUNCTION IF EXISTS pack_inmobiliario_cma_calculos_solo_informe()")
    op.execute("DROP FUNCTION IF EXISTS pack_inmobiliario_cma_no_vaciar()")
    for tabla in (COMPARABLES, CALCULOS):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {tabla}")
        op.execute(f"ALTER TABLE {tabla} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {tabla} DISABLE ROW LEVEL SECURITY")
        op.drop_table(tabla)
    op.execute(f"ALTER TABLE {INMUEBLES} DROP CONSTRAINT IF EXISTS ck_pack_inmobiliario_inmuebles_cierre")
    op.execute(f"ALTER TABLE {INMUEBLES} DROP COLUMN IF EXISTS cerrado_at")
    op.execute(f"ALTER TABLE {INMUEBLES} DROP COLUMN IF EXISTS precio_cierre")
