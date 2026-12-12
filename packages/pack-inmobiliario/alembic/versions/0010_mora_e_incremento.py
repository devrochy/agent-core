"""Mora e incremento anual del canon (HU-INMO-24, ADR-0156 §8, ADR-0160).

- `contratos`: `uso` (vivienda / comercial), la regla de incremento pactada (`regla_incremento`, `puntos_adicionales`) y
  `en_mora_desde` (cuándo entró en mora el cobro). Columnas nuevas con valor por defecto constante: sin reescritura de la tabla.
  Los contratos que ya existen quedan como `vivienda` con regla `ipc`: lo más conservador (el tope legal los cubre).
- `ajustes_canon`: la propuesta de incremento de cada aniversario (propuesto → aprobado → notificado → aplicado, o descartado).
  Único `(tenant_id, contrato_id, fecha_efectiva)` mientras no esté descartado: el cron diario no propone dos veces.
  Tabla de NEGOCIO con RLS forzada; sin DELETE (invariante 8), grants `SELECT, INSERT, UPDATE`. El downgrade se niega si hay ajustes.

Revision ID: pack_inmobiliario_0010
Revises: pack_inmobiliario_0009
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "pack_inmobiliario_0010"
# Cuelga de la cabeza vigente (0009, contratos); si otra HU aterriza antes, se re-apunta al rebasar.
down_revision = "pack_inmobiliario_0009"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
CONTRATOS = "pack_inmobiliario_contratos"
AJUSTES = "pack_inmobiliario_ajustes_canon"

USOS = ("vivienda", "comercial")
REGLAS_INCREMENTO = ("ipc", "ipc_mas_puntos", "fijo_pct", "ninguno")
ESTADOS_AJUSTE = ("propuesto", "aprobado", "notificado", "aplicado", "descartado")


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

    # ------------------------------------------------------------ contratos: uso, regla pactada y mora
    op.add_column(CONTRATOS, sa.Column("uso", sa.Text(), nullable=False, server_default="vivienda"))
    op.add_column(
        CONTRATOS, sa.Column("regla_incremento", sa.Text(), nullable=False, server_default="ipc")
    )
    # Puntos sobre el IPC (`ipc_mas_puntos`) o porcentaje fijo (`fijo_pct`), según la regla.
    op.add_column(
        CONTRATOS,
        sa.Column("puntos_adicionales", sa.Numeric(5, 2), nullable=False, server_default="0"),
    )
    op.add_column(CONTRATOS, sa.Column("en_mora_desde", _TS, nullable=True))
    op.create_check_constraint("ck_contratos_uso", CONTRATOS, f"uso IN ({_lista(USOS)})")
    op.create_check_constraint(
        "ck_contratos_regla_incremento",
        CONTRATOS,
        f"regla_incremento IN ({_lista(REGLAS_INCREMENTO)})",
    )
    op.create_check_constraint(
        "ck_contratos_puntos", CONTRATOS, "puntos_adicionales >= 0 AND puntos_adicionales <= 100"
    )

    # ------------------------------------------------------------ ajustes del canon
    op.create_table(
        AJUSTES,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("contrato_id", _UUID, nullable=False),
        sa.Column("canon_anterior", sa.Numeric(14, 2), nullable=False),
        sa.Column("canon_nuevo", sa.Numeric(14, 2), nullable=False),
        sa.Column("ipc_aplicado", sa.Numeric(6, 3), nullable=True),
        # El tope legal de vivienda (Ley 820, art. 20); NULL en comercial: no aplica.
        sa.Column("tope_calculado", sa.Numeric(14, 2), nullable=True),
        sa.Column("fecha_efectiva", sa.Date(), nullable=False),
        sa.Column("estado", sa.Text(), nullable=False, server_default="propuesto"),
        sa.Column("aprobado_por", _UUID, nullable=True),
        sa.Column("aprobado_at", _TS, nullable=True),
        sa.Column("notificado_at", _TS, nullable=True),
        sa.Column("aplicado_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "contrato_id"],
            [f"{CONTRATOS}.tenant_id", f"{CONTRATOS}.id"],
            name="fk_pack_inmobiliario_ajustes_canon_contrato",
        ),
        sa.CheckConstraint(
            f"estado IN ({_lista(ESTADOS_AJUSTE)})", name="ck_ajustes_canon_estado"
        ),
        sa.CheckConstraint(
            "canon_anterior > 0 AND canon_nuevo > 0", name="ck_ajustes_canon_montos"
        ),
        # Un ajuste de vivienda nunca supera su tope.
        sa.CheckConstraint(
            "tope_calculado IS NULL OR canon_nuevo <= tope_calculado", name="ck_ajustes_canon_tope"
        ),
        sa.CheckConstraint(
            "tope_calculado IS NULL OR (ipc_aplicado IS NOT NULL AND ipc_aplicado BETWEEN 0 AND 30"
            " AND tope_calculado <= canon_anterior * (1 + ipc_aplicado / 100))",
            name="ck_ajustes_canon_ipc",
        ),
        sa.CheckConstraint(
            "(estado = 'aplicado') = (aplicado_at IS NOT NULL)", name="ck_ajustes_canon_aplicado"
        ),
        sa.CheckConstraint(
            "estado NOT IN ('aprobado', 'notificado', 'aplicado') OR aprobado_at IS NOT NULL",
            name="ck_ajustes_canon_aprobado",
        ),
    )
    # El cron diario no propone dos veces el mismo aniversario; un ajuste descartado libera el aniversario.
    op.create_index(
        "uq_pack_inmobiliario_ajustes_canon_aniversario",
        AJUSTES,
        ["tenant_id", "contrato_id", "fecha_efectiva"],
        unique=True,
        postgresql_where=sa.text("estado <> 'descartado'"),
    )
    op.create_index(
        "ix_pack_inmobiliario_ajustes_canon_estado", AJUSTES, ["tenant_id", "estado", "fecha_efectiva"]
    )
    _rls(AJUSTES)


def downgrade() -> None:
    # Sin borrado físico: si ya hay ajustes, revertir los destruiría.
    op.execute("SET LOCAL row_security = off")
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {AJUSTES}) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0010: hay ajustes de canon; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {AJUSTES}")
    op.execute(f"ALTER TABLE {AJUSTES} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {AJUSTES} DISABLE ROW LEVEL SECURITY")
    op.drop_table(AJUSTES)
    for restriccion in ("ck_contratos_puntos", "ck_contratos_regla_incremento", "ck_contratos_uso"):
        op.drop_constraint(restriccion, CONTRATOS, type_="check")
    for columna in ("en_mora_desde", "puntos_adicionales", "regla_incremento", "uso"):
        op.drop_column(CONTRATOS, columna)
