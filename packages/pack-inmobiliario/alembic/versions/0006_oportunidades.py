"""Oportunidades y su historia: el pipeline comercial de la vertical (ADR-0156 §7, HU-INMO-20).

Dos tablas de NEGOCIO con RLS forzada:

- `pack_inmobiliario_oportunidades`: un cliente (`Customer` del core, ADR-0022) que compra, arrienda o capta, con etapa,
  asesor, inmueble de interés y zona. Es el pipeline PROPIO de la vertical; el lead sigue siendo el `Customer` y la
  vista global de leads lo muestra por `LeadProvider` (ADR-0056). Único parcial `(tenant_id, customer_id, tipo)` mientras
  la oportunidad esté abierta: crearla dos veces es idempotente y «la oportunidad del cliente» es unívoca.
- `pack_inmobiliario_oportunidad_eventos`: historia APPEND-ONLY (alta, cambio de etapa, asignación, nota). Sin
  `updated_at` ni `deleted_at`; el trigger de 0002 solo deja pasar la anonimización de `detalle` (ADR-0164) y un trigger
  por sentencia rechaza el vaciado. Nunca una RULE: `purge_tenant` apaga triggers con `session_replication_role`.

FK compuestas `(tenant_id, x_id) → (tenant_id, id)`. Grants `SELECT, INSERT, UPDATE` (en eventos el UPDATE solo lo deja
pasar el trigger para anonimizar). Sin `origen`, `proxima_accion_at` ni `custom`: el origen y el seguimiento del lead son del core (ADR-0193). Tablas nuevas y vacías: sin reescritura. El downgrade se niega si ya hay oportunidades.

Revision ID: pack_inmobiliario_0006
Revises: pack_inmobiliario_0005
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "pack_inmobiliario_0006"
# Cuelga de la cabeza vigente (0005, cercanías). 0004 (captaciones, HU-INMO-11) y la de HU-INMO-12 se encadenan sobre la que haya.
down_revision = "pack_inmobiliario_0005"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
INMUEBLES = "pack_inmobiliario_inmuebles"
OPORTUNIDADES = "pack_inmobiliario_oportunidades"
EVENTOS = "pack_inmobiliario_oportunidad_eventos"

TIPOS = ("compra", "arriendo", "captacion")
ETAPAS = ("nuevo", "contactado", "visita", "oferta", "separado", "cerrado_ganado", "cerrado_perdido")
MOTIVOS_PERDIDA = ("precio", "sin_respuesta", "compro_en_otro_lado", "no_era_para_el", "otro")
EVENTOS_TIPO = ("creada", "etapa", "asignacion", "nota", "oferta")


def _lista(valores: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in valores)


def _rls(tabla: str) -> None:
    op.execute(f"ALTER TABLE {tabla} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {tabla} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {tabla} USING (tenant_id = {RLS}) WITH CHECK (tenant_id = {RLS})")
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

    # ------------------------------------------------------------ oportunidades
    op.create_table(
        OPORTUNIDADES,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("customer_id", _UUID, nullable=False),  # UUID lógico al core: sin FK (el core no depende del pack)
        sa.Column("tipo", sa.Text(), nullable=False),
        sa.Column("etapa", sa.Text(), nullable=False, server_default="nuevo"),
        sa.Column("inmueble_id", _UUID, nullable=True),
        sa.Column("zona_id", _UUID, nullable=True),  # sin FK hasta que HU-INMO-12 cree `zonas`
        sa.Column("asesor_admin_id", _UUID, nullable=True),
        sa.Column("valor_estimado", sa.Numeric(14, 2), nullable=True),
        sa.Column("motivo_perdida", sa.Text(), nullable=True),
        sa.Column("ultima_actividad_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("cerrada_at", _TS, nullable=True),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "inmueble_id"],
            [f"{INMUEBLES}.tenant_id", f"{INMUEBLES}.id"],
            name="fk_pack_inmobiliario_oportunidades_inmueble",
        ),
        sa.CheckConstraint(f"tipo IN ({_lista(TIPOS)})", name="ck_oportunidades_tipo"),
        sa.CheckConstraint(f"etapa IN ({_lista(ETAPAS)})", name="ck_oportunidades_etapa"),
        # Catálogo cerrado del core (`core.leads.catalogo.MOTIVOS_DE_PERDIDA`): sin texto libre ni datos personales.
        sa.CheckConstraint(
            f"motivo_perdida IS NULL OR motivo_perdida IN ({_lista(MOTIVOS_PERDIDA)})", name="ck_oportunidades_motivo"
        ),
        sa.CheckConstraint("valor_estimado IS NULL OR valor_estimado >= 0", name="ck_oportunidades_valor"),
        sa.CheckConstraint(
            "(etapa IN ('cerrado_ganado', 'cerrado_perdido')) = (cerrada_at IS NOT NULL)",
            name="ck_oportunidades_cierre",
        ),
    )
    # Una oportunidad ABIERTA por cliente y tipo: hace idempotente el alta y unívoco el hook de la visita.
    op.create_index(
        "uq_pack_inmobiliario_oportunidades_abierta",
        OPORTUNIDADES,
        ["tenant_id", "customer_id", "tipo"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL AND cerrada_at IS NULL"),
    )
    op.create_index(
        "ix_pack_inmobiliario_oportunidades_tablero", OPORTUNIDADES, ["tenant_id", "etapa", "asesor_admin_id"]
    )
    op.create_index("ix_pack_inmobiliario_oportunidades_asesor", OPORTUNIDADES, ["tenant_id", "asesor_admin_id"])
    op.create_index("ix_pack_inmobiliario_oportunidades_cliente", OPORTUNIDADES, ["tenant_id", "customer_id"])
    op.create_index("ix_pack_inmobiliario_oportunidades_inmueble", OPORTUNIDADES, ["tenant_id", "inmueble_id"])
    _rls(OPORTUNIDADES)

    # ------------------------------------------------------------ eventos (append-only)
    op.create_table(
        EVENTOS,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("oportunidad_id", _UUID, nullable=False),
        sa.Column("tipo", sa.Text(), nullable=False),
        sa.Column("etapa_antes", sa.Text(), nullable=True),
        sa.Column("etapa_despues", sa.Text(), nullable=True),
        sa.Column("asesor_antes", _UUID, nullable=True),
        sa.Column("asesor_despues", _UUID, nullable=True),
        # Quién lo hizo: `sistema`, `asistente` o `admin:<uuid>`.
        sa.Column("actor", sa.Text(), nullable=False),
        # Dato libre (motivo de asignación, nota, monto). Puede llevar datos personales: es la columna que se anonimiza.
        sa.Column("detalle", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("dedupe_key", sa.Text(), nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "oportunidad_id"],
            [f"{OPORTUNIDADES}.tenant_id", f"{OPORTUNIDADES}.id"],
            name="fk_pack_inmobiliario_oportunidad_eventos_oportunidad",
        ),
        sa.CheckConstraint(f"tipo IN ({_lista(EVENTOS_TIPO)})", name="ck_oportunidad_eventos_tipo"),
    )
    op.create_index(
        "ix_pack_inmobiliario_oportunidad_eventos_historia", EVENTOS, ["tenant_id", "oportunidad_id", "created_at"]
    )
    op.create_index(
        "uq_pack_inmobiliario_oportunidad_eventos_dedupe",
        EVENTOS,
        ["tenant_id", "dedupe_key"],
        unique=True,
        postgresql_where=sa.text("dedupe_key IS NOT NULL"),
    )
    _rls(EVENTOS)
    # Append-only: UPDATE solo para anonimizar `detalle`; DELETE y vaciado, nunca.
    op.execute(
        f"""
        CREATE TRIGGER oportunidad_eventos_solo_anonimizar BEFORE UPDATE OR DELETE ON {EVENTOS}
        FOR EACH ROW EXECUTE FUNCTION pack_inmobiliario_solo_anonimizar('detalle')
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION pack_inmobiliario_oportunidad_eventos_no_vaciar() RETURNS trigger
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
        CREATE TRIGGER oportunidad_eventos_no_vaciar BEFORE TRUNCATE ON {EVENTOS}
        FOR EACH STATEMENT EXECUTE FUNCTION pack_inmobiliario_oportunidad_eventos_no_vaciar()
        """
    )


def downgrade() -> None:
    # Sin borrado físico: si ya hay oportunidades, revertir las destruiría.
    op.execute("SET LOCAL row_security = off")  # el chequeo debe ver todas las filas aunque la RLS esté forzada
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {OPORTUNIDADES}) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0006: hay oportunidades; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    op.execute(f"DROP TRIGGER IF EXISTS oportunidad_eventos_no_vaciar ON {EVENTOS}")
    op.execute(f"DROP TRIGGER IF EXISTS oportunidad_eventos_solo_anonimizar ON {EVENTOS}")
    op.execute("DROP FUNCTION IF EXISTS pack_inmobiliario_oportunidad_eventos_no_vaciar()")
    for tabla in (EVENTOS, OPORTUNIDADES):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {tabla}")
        op.execute(f"ALTER TABLE {tabla} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {tabla} DISABLE ROW LEVEL SECURITY")
        op.drop_table(tabla)
