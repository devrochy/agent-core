"""Captaciones del pack inmobiliario (ADR-0156 §1, HU-INMO-11).

`pack_inmobiliario_captaciones`: el inmueble que un propietario ofrece, antes de ser inventario. Lo crea el asistente
por WhatsApp o el formulario (HU-INMO-18) o el asesor desde el panel (esta HU); un asesor la valida y, al aprobarla, nace
el inmueble en `borrador`. Esta migración trae la tabla y la FK compuesta `inmuebles(tenant_id, captacion_id)`; los
flujos de captación del asistente llegan con HU-INMO-18 sobre la misma tabla.

Aislamiento: PK `(tenant_id, id)`, RLS habilitada y FORZADA con `nullif`, grants `SELECT, INSERT, UPDATE` (sin DELETE,
invariante 8), FK compuestas, únicos que empiezan por `tenant_id`. Un propietario solo tiene un borrador abierto.

Tabla nueva y vacía: sin reescritura. La FK desde `inmuebles` se crea sobre `captacion_id` sin valores (HU-INMO-10 lo
dejó como uuid suelto): validación inmediata, sin bloqueos largos. El downgrade se niega si ya hay captaciones.

Revision ID: pack_inmobiliario_0004
Revises: pack_inmobiliario_0001
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "pack_inmobiliario_0004"
down_revision = "pack_inmobiliario_0002"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
INMUEBLES = "pack_inmobiliario_inmuebles"
CAPTACIONES = "pack_inmobiliario_captaciones"
ESTADOS = ("borrador", "enviada", "en_validacion", "aprobada", "rechazada")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        CAPTACIONES,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        # FK lógica al cliente del core: la valida el servicio bajo RLS.
        sa.Column("propietario_customer_id", _UUID, nullable=True),
        sa.Column("canal", sa.Text(), nullable=False, server_default="panel"),
        sa.Column("estado", sa.Text(), nullable=False, server_default="borrador"),
        # Datos del inmueble ofrecido (mismos nombres que `Inmueble`), validados por el servicio antes de aprobar.
        sa.Column("datos", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        # Claves de las fotos bajo `<slug>/captaciones/<id>/` (core.almacenamiento).
        sa.Column("fotos", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("inmueble_id", _UUID, nullable=True),
        # Ubicación, fotos y `duplicado_de` (inmuebles a ≤ 30 m) que calcula el servicio al enviar.
        sa.Column("validaciones", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("asesor_admin_id", _UUID, nullable=True),
        sa.Column("motivo_rechazo", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("revisada_at", _TS, nullable=True),
        sa.Column("custom", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "inmueble_id"],
            [f"{INMUEBLES}.tenant_id", f"{INMUEBLES}.id"],
            name="fk_pack_inmobiliario_captaciones_inmueble",
        ),
        sa.CheckConstraint("canal IN ('whatsapp', 'formulario', 'panel')", name="ck_captaciones_canal"),
        sa.CheckConstraint(
            "estado IN (" + ", ".join(f"'{e}'" for e in ESTADOS) + ")", name="ck_captaciones_estado"
        ),
        sa.CheckConstraint("estado <> 'rechazada' OR motivo_rechazo IS NOT NULL", name="ck_captaciones_motivo"),
        sa.CheckConstraint("estado <> 'aprobada' OR inmueble_id IS NOT NULL", name="ck_captaciones_aprobada_inmueble"),
    )
    op.create_index(
        "uq_pack_inmobiliario_captaciones_idem",
        CAPTACIONES,
        ["tenant_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL AND deleted_at IS NULL"),
    )
    op.create_index(
        "uq_pack_inmobiliario_captaciones_borrador",
        CAPTACIONES,
        ["tenant_id", "propietario_customer_id"],
        unique=True,
        postgresql_where=sa.text("estado = 'borrador' AND deleted_at IS NULL AND propietario_customer_id IS NOT NULL"),
    )
    op.create_index("ix_pack_inmobiliario_captaciones_estado", CAPTACIONES, ["tenant_id", "estado", "created_at"])
    op.create_index(
        "ix_pack_inmobiliario_captaciones_asesor", CAPTACIONES, ["tenant_id", "asesor_admin_id", "estado"]
    )

    op.execute(f"ALTER TABLE {CAPTACIONES} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {CAPTACIONES} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {CAPTACIONES} USING (tenant_id = {RLS}) WITH CHECK (tenant_id = {RLS})"
    )
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                REVOKE ALL ON {CAPTACIONES} FROM app_runtime;
                GRANT SELECT, INSERT, UPDATE ON {CAPTACIONES} TO app_runtime;
            END IF;
        END $do$;
        """
    )

    # `inmuebles.captacion_id` (uuid suelto desde HU-INMO-10) pasa a FK compuesta.
    op.create_foreign_key(
        "fk_pack_inmobiliario_inmuebles_captacion",
        INMUEBLES,
        CAPTACIONES,
        ["tenant_id", "captacion_id"],
        ["tenant_id", "id"],
    )
    # Una captación origina a lo sumo un inmueble vivo (aprobar dos veces no duplica).
    op.create_index(
        "uq_pack_inmobiliario_inmuebles_captacion",
        INMUEBLES,
        ["tenant_id", "captacion_id"],
        unique=True,
        postgresql_where=sa.text("captacion_id IS NOT NULL AND deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {CAPTACIONES}) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0004: hay captaciones; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    op.drop_index("uq_pack_inmobiliario_inmuebles_captacion", table_name=INMUEBLES)
    op.drop_constraint("fk_pack_inmobiliario_inmuebles_captacion", INMUEBLES, type_="foreignkey")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {CAPTACIONES}")
    op.execute(f"ALTER TABLE {CAPTACIONES} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {CAPTACIONES} DISABLE ROW LEVEL SECURITY")
    op.drop_table(CAPTACIONES)
