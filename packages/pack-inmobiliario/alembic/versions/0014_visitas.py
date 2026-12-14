"""Visitas con el asesor del inmueble (HU-INMO-19, ADR-0156, ADR-0159, design.md «Tablas»).

Una tabla de NEGOCIO con RLS forzada: `pack_inmobiliario_visitas`. Es la visita del cliente a un inmueble, con su asesor y la
cita que la respalda en la agenda del asesor (`reserva_ref`, la referencia local con que se reservó; `reserva_id`, el id de la
cita de pack-calendar que correlaciona `appointment.*`). Pack-calendar es dueño de la cita; aquí solo hay un vínculo opaco.

- Una visita ACTIVA (`agendada` o `reprogramada`) por cliente e inmueble: índice único parcial. Repetir «agéndame» no abre una segunda.
- `reserva_ref` único (parcial, sin borradas): hace idempotente el alta cuando el proceso muere entre la reserva y el insert.
- Sin texto libre de la persona: la supresión por titular conserva la visita (es agenda y métrica del negocio) y el `Customer`
  ya queda anonimizado por el core (ADR-0164). La dirección exacta NO se copia aquí: solo la marca `direccion_revelada_at`.
- Tabla mutable (reprogramar, cancelar, realizar): sin trigger de solo-anonimizar. Grants `SELECT, INSERT, UPDATE` (sin DELETE).

Tabla nueva y vacía: sin reescritura. El downgrade se niega si ya hay visitas.

Revision ID: pack_inmobiliario_0014
Revises: pack_inmobiliario_0013
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "pack_inmobiliario_0014"
# Cuelga de la cabeza vigente de feat/inmoagent al abrir el PR; si otra HU aterriza antes, quien llegue después se re-encadena
# (test_un_solo_head).
down_revision = "pack_inmobiliario_0013"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
VISITAS = "pack_inmobiliario_visitas"
ESTADOS = ("agendada", "reprogramada", "cancelada", "realizada", "no_asistio")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        VISITAS,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("inmueble_id", _UUID, nullable=False),
        # UUID lógico al core (`customers`): nullable porque un titular suprimido podría perder el vínculo.
        sa.Column("customer_id", _UUID, nullable=True),
        sa.Column("asesor_admin_id", _UUID, nullable=True),
        sa.Column("reserva_ref", sa.Text(), nullable=False),
        sa.Column("reserva_id", _UUID, nullable=True),
        sa.Column("inicio", _TS, nullable=False),
        sa.Column("fin", _TS, nullable=False),
        sa.Column("estado", sa.Text(), nullable=False, server_default="agendada"),
        sa.Column("direccion_revelada_at", _TS, nullable=True),
        sa.Column("calificacion", sa.SmallInteger(), nullable=True),
        sa.Column("interes_post", sa.Text(), nullable=True),
        sa.Column("oportunidad_id", _UUID, nullable=True),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.CheckConstraint("estado IN (" + ", ".join(f"'{e}'" for e in ESTADOS) + ")", name="ck_visitas_estado"),
        sa.CheckConstraint("fin > inicio", name="ck_visitas_rango"),
        sa.CheckConstraint("calificacion IS NULL OR calificacion BETWEEN 1 AND 5", name="ck_visitas_calificacion"),
    )
    # Idempotencia del alta: la misma reserva no abre dos visitas.
    op.create_index(
        "uq_pack_inmobiliario_visitas_reserva",
        VISITAS,
        ["tenant_id", "reserva_ref"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    # Una visita viva por cliente e inmueble (design.md: «queda una sola visita»).
    op.create_index(
        "uq_pack_inmobiliario_visitas_activa",
        VISITAS,
        ["tenant_id", "customer_id", "inmueble_id"],
        unique=True,
        postgresql_where=sa.text("estado IN ('agendada', 'reprogramada') AND deleted_at IS NULL"),
    )
    # Agenda del asesor (su lista de visitas, conflicto de horario) y visitas del cliente por estado.
    op.create_index("ix_pack_inmobiliario_visitas_asesor", VISITAS, ["tenant_id", "asesor_admin_id", "inicio"])
    op.create_index("ix_pack_inmobiliario_visitas_cliente", VISITAS, ["tenant_id", "customer_id", "estado"])
    # Cruce con `appointment.*` por la cita.
    op.create_index(
        "ix_pack_inmobiliario_visitas_reserva_id",
        VISITAS,
        ["tenant_id", "reserva_id"],
        postgresql_where=sa.text("reserva_id IS NOT NULL"),
    )

    op.execute(f"ALTER TABLE {VISITAS} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {VISITAS} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {VISITAS} USING (tenant_id = {RLS}) WITH CHECK (tenant_id = {RLS})")
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                REVOKE ALL ON {VISITAS} FROM app_runtime;
                GRANT SELECT, INSERT, UPDATE ON {VISITAS} TO app_runtime;
            END IF;
        END $do$;
        """
    )


def downgrade() -> None:
    # Sin borrado físico: si ya hay visitas, revertir las destruiría.
    op.execute("SET LOCAL row_security = off")  # el chequeo debe ver todas las filas aunque la RLS esté forzada
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {VISITAS}) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0014: hay visitas; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {VISITAS}")
    op.execute(f"ALTER TABLE {VISITAS} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {VISITAS} DISABLE ROW LEVEL SECURITY")
    op.drop_table(VISITAS)
