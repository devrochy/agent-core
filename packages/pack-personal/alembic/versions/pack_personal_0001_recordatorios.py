"""Recordatorios de pago propios del asistente personal (ADR-0227 §4, HU-PERS-06).

Una tabla de NEGOCIO: `pack_personal_recordatorios`. El dueño de cada fila es el AGENTE (`agent_id`): dos asistentes
personales del mismo negocio no ven los pagos del otro. `customer_id` es la persona que lo pidió (a quien avisará
HU-PERS-07). Ambos son FK lógicas al core (sin constraint), como en el resto de los packs.

- `fecha` es la PRÓXIMA fecha de vencimiento; `dia_ancla` guarda el día del mes original (un mensual del 31 vuelve al
  31 en los meses que lo tienen) para que el aviso de HU-PERS-07 no tenga que migrar la tabla.
- `monto` y `moneda` van juntos o ninguno; la moneda la fija el servidor, nunca el modelo.
- Cancelar es `deleted_at` (invariante 8): el runtime no tiene DELETE.
- La clave de idempotencia es única por agente, también tras cancelar: un reintento no recrea lo cancelado.

Tabla nueva y vacía: sin reescritura ni bloqueos largos. El downgrade se niega si ya hay recordatorios.

Revision ID: pack_personal_0001
Revises:
Create Date: 2026-12-15
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "pack_personal_0001"
down_revision = None
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
TABLA = "pack_personal_recordatorios"
RECURRENCIAS = ("ninguna", "semanal", "mensual", "anual")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        TABLA,
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("id", _UUID, nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("agent_id", _UUID, nullable=False),
        sa.Column("customer_id", _UUID, nullable=False),
        sa.Column("titulo", sa.Text(), nullable=False),
        sa.Column("fecha", sa.Date(), nullable=False),
        sa.Column("dia_ancla", sa.SmallInteger(), nullable=False),
        sa.Column("monto", sa.Numeric(14, 2), nullable=True),
        sa.Column("moneda", sa.Text(), nullable=True),
        sa.Column("recurrencia", sa.Text(), nullable=False, server_default="ninguna"),
        sa.Column("aviso_dias_antes", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.CheckConstraint("char_length(titulo) BETWEEN 1 AND 120", name="ck_recordatorios_titulo"),
        sa.CheckConstraint("dia_ancla BETWEEN 1 AND 31", name="ck_recordatorios_dia_ancla"),
        sa.CheckConstraint(
            "monto IS NULL OR (monto > 0 AND monto < 1000000000000)", name="ck_recordatorios_monto"
        ),
        sa.CheckConstraint(
            "moneda IS NULL OR moneda ~ '^[A-Z]{3}$'", name="ck_recordatorios_moneda"
        ),
        sa.CheckConstraint(
            "(monto IS NULL) = (moneda IS NULL)", name="ck_recordatorios_monto_y_moneda"
        ),
        sa.CheckConstraint(
            "recurrencia IN (" + ", ".join(f"'{r}'" for r in RECURRENCIAS) + ")",
            name="ck_recordatorios_recurrencia",
        ),
        sa.CheckConstraint("aviso_dias_antes BETWEEN 0 AND 60", name="ck_recordatorios_aviso"),
    )
    # Un reintento no recrea lo ya anotado ni lo ya cancelado (sin condición de `deleted_at`).
    op.create_index(
        "uq_recordatorios_idempotencia",
        TABLA,
        ["tenant_id", "agent_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_recordatorios_agente_fecha",
        TABLA,
        ["tenant_id", "agent_id", "fecha"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.execute(f"ALTER TABLE {TABLA} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLA} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLA} USING (tenant_id = {RLS}) WITH CHECK (tenant_id = {RLS})"
    )
    # Mínimo privilegio: el runtime no borra (invariante 8).
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                REVOKE ALL ON {TABLA} FROM app_runtime;
                GRANT SELECT, INSERT, UPDATE ON {TABLA} TO app_runtime;
            END IF;
        END $do$;
        """
    )


def downgrade() -> None:
    # Sin borrado físico: si ya hay recordatorios, revertir los destruiría.
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {TABLA}) THEN
                RAISE EXCEPTION 'pack_personal_0001: hay recordatorios; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLA}")
    op.execute(f"ALTER TABLE {TABLA} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLA} DISABLE ROW LEVEL SECURITY")
    op.drop_table(TABLA)
