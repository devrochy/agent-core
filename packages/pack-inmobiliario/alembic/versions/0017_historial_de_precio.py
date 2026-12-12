"""Historial de precio y aviso de baja (HU-INMO-39, ADR-0156).

Una tabla append-only de NEGOCIO con RLS forzada: `pack_inmobiliario_precio_historial`. Un trigger sobre los inmuebles
PUBLICADOS agrega una fila por campo que cambia (`precio_venta` o `canon_mensual`) con el valor anterior, el nuevo y quién lo
cambió (`actualizado_por`). Nadie más escribe ahí:

- El trigger es `SECURITY DEFINER` (decisión del dueño de la integración sobre la HU, que decía INVOKER): `app_runtime` solo
  tiene `SELECT` en la tabla, así que el runtime no puede inventar ni retocar una baja. La función fija `search_path`,
  califica la tabla con su esquema y toma el `tenant_id` SIEMPRE de `NEW`. El dueño de la función (rol de migraciones) tiene
  BYPASSRLS, así que el WITH CHECK de la policy NO actúa en su INSERT: el aislamiento descansa en que `NEW` ya pasó la RLS de los
  inmuebles con el rol del runtime, en la FK compuesta `(tenant_id, inmueble_id)` y en una guarda explícita contra el negocio de la sesión.
- Append-only con el mismo trigger de las demás tablas del pack (`pack_inmobiliario_solo_anonimizar`, sin columnas personales:
  ningún UPDATE ni DELETE) y uno de vaciado por sentencia. El trigger de la tabla no la protege de `session_replication_role =
  replica` (lo usa `purge_tenant`), a propósito: ver 0002.

El evento del aviso NO lo emite el trigger: lo emite el cron de la aplicación (`avisos_baja_precio`), que compara la baja NETA
(un ajuste y su corrección no avisan) y deja su estado en dos columnas nullable de los inmuebles:

- `precio_bajo_revisado_at`: marca de agua; el cron solo mira el historial POSTERIOR.
- `precio_bajo_avisado_at`: cuándo avisó por última vez; dos bajas en 24 h dan un solo aviso.

Esas columnas no disparan el trigger de historial (solo mira `precio_venta` y `canon_mensual`).

Revision ID: pack_inmobiliario_0017
Revises: pack_inmobiliario_0016
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "pack_inmobiliario_0017"
# Cuelga de la cabeza vigente de feat/inmoagent al abrir el PR (0016, HU-INMO-22); si otra HU aterriza antes, quien llegue
# después se re-encadena (test_un_solo_head).
down_revision = "pack_inmobiliario_0016"
branch_labels = None
depends_on = None

HISTORIAL = "pack_inmobiliario_precio_historial"
INMUEBLES = "pack_inmobiliario_inmuebles"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
RLS = "(NULLIF(current_setting('app.tenant_id', true), ''))::uuid"
CAMPOS = ("precio_venta", "canon_mensual")
IX_HISTORIAL = "ix_pack_inmobiliario_precio_historial_inmueble"
IX_RECIENTES = "ix_pack_inmobiliario_precio_historial_recientes"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        HISTORIAL,
        sa.Column("id", _UUID, nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("inmueble_id", _UUID, nullable=False),
        sa.Column("campo", sa.Text(), nullable=False),
        sa.Column("valor_anterior", sa.Numeric(14, 2), nullable=True),
        sa.Column("valor_nuevo", sa.Numeric(14, 2), nullable=True),
        # Quién lo cambió: `actualizado_por` del inmueble (un administrador del negocio); NULL = el sistema o el asistente.
        sa.Column("cambiado_por", _UUID, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "inmueble_id"],
            [f"{INMUEBLES}.tenant_id", f"{INMUEBLES}.id"],
            name="fk_pack_inmobiliario_precio_historial_inmueble",
        ),
        sa.CheckConstraint("campo IN ('precio_venta', 'canon_mensual')", name="ck_pack_inmobiliario_precio_historial_campo"),
    )
    op.create_index(IX_HISTORIAL, HISTORIAL, ["tenant_id", "inmueble_id", "created_at"])
    # El cron del aviso barre lo reciente de todo el negocio.
    op.create_index(IX_RECIENTES, HISTORIAL, ["tenant_id", "created_at"])
    op.execute(f"ALTER TABLE {HISTORIAL} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {HISTORIAL} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {HISTORIAL} USING (tenant_id = {RLS}) WITH CHECK (tenant_id = {RLS})")
    # Mínimo privilegio: el runtime solo LEE; escribe el trigger (SECURITY DEFINER) y nadie borra (invariante 8).
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                REVOKE ALL ON {HISTORIAL} FROM app_runtime;
                GRANT SELECT ON {HISTORIAL} TO app_runtime;
            END IF;
        END $do$;
        """
    )

    # Append-only: ni UPDATE ni DELETE (la función de 0002 sin columnas personales) ni vaciado.
    op.execute(
        f"""
        CREATE TRIGGER precio_historial_solo_anonimizar BEFORE UPDATE OR DELETE ON {HISTORIAL}
        FOR EACH ROW EXECUTE FUNCTION pack_inmobiliario_solo_anonimizar()
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION pack_inmobiliario_precio_historial_no_vaciar() RETURNS trigger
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
        CREATE TRIGGER precio_historial_no_vaciar BEFORE TRUNCATE ON {HISTORIAL}
        FOR EACH STATEMENT EXECUTE FUNCTION pack_inmobiliario_precio_historial_no_vaciar()
        """
    )

    # El historial: una fila por campo que cambia en un inmueble publicado.
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION pack_inmobiliario_registrar_precio() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NULLIF(current_setting('app.tenant_id', true), '') IS NOT NULL
               AND NEW.tenant_id IS DISTINCT FROM NULLIF(current_setting('app.tenant_id', true), '')::uuid THEN
                RAISE EXCEPTION 'el inmueble no es del negocio de la sesión' USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF NEW.estado_comercial <> 'publicado' THEN
                RETURN NEW;
            END IF;
            IF NEW.precio_venta IS DISTINCT FROM OLD.precio_venta THEN
                INSERT INTO public.{HISTORIAL} (tenant_id, inmueble_id, campo, valor_anterior, valor_nuevo, cambiado_por)
                VALUES (NEW.tenant_id, NEW.id, 'precio_venta', OLD.precio_venta, NEW.precio_venta, NEW.actualizado_por);
            END IF;
            IF NEW.canon_mensual IS DISTINCT FROM OLD.canon_mensual THEN
                INSERT INTO public.{HISTORIAL} (tenant_id, inmueble_id, campo, valor_anterior, valor_nuevo, cambiado_por)
                VALUES (NEW.tenant_id, NEW.id, 'canon_mensual', OLD.canon_mensual, NEW.canon_mensual, NEW.actualizado_por);
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        f"""
        CREATE TRIGGER pack_inmobiliario_inmuebles_precio AFTER UPDATE OF precio_venta, canon_mensual ON {INMUEBLES}
        FOR EACH ROW
        WHEN (OLD.precio_venta IS DISTINCT FROM NEW.precio_venta OR OLD.canon_mensual IS DISTINCT FROM NEW.canon_mensual)
        EXECUTE FUNCTION pack_inmobiliario_registrar_precio()
        """
    )
    op.execute("REVOKE ALL ON FUNCTION pack_inmobiliario_registrar_precio() FROM PUBLIC")

    # Estado del aviso por inmueble (columnas nullable: sin reescritura de la tabla).
    op.add_column(INMUEBLES, sa.Column("precio_bajo_revisado_at", _TS, nullable=True))
    op.add_column(INMUEBLES, sa.Column("precio_bajo_avisado_at", _TS, nullable=True))


def downgrade() -> None:
    # Sin borrado físico: si ya hay historial, revertir lo destruiría.
    op.execute("SET LOCAL row_security = off")  # el chequeo debe ver todas las filas aunque la RLS esté forzada
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {HISTORIAL}) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0017: hay historial de precio; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    op.drop_column(INMUEBLES, "precio_bajo_avisado_at")
    op.drop_column(INMUEBLES, "precio_bajo_revisado_at")
    op.execute(f"DROP TRIGGER IF EXISTS pack_inmobiliario_inmuebles_precio ON {INMUEBLES}")
    op.execute("DROP FUNCTION IF EXISTS pack_inmobiliario_registrar_precio()")
    op.execute(f"DROP TRIGGER IF EXISTS precio_historial_no_vaciar ON {HISTORIAL}")
    op.execute(f"DROP TRIGGER IF EXISTS precio_historial_solo_anonimizar ON {HISTORIAL}")
    op.execute("DROP FUNCTION IF EXISTS pack_inmobiliario_precio_historial_no_vaciar()")
    op.drop_table(HISTORIAL)
