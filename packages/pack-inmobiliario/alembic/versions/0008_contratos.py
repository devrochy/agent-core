"""Contratos de arriendo y el espejo de sus cargos (ADR-0156 §8, ADR-0160, HU-INMO-23).

Dos tablas de NEGOCIO con RLS forzada:

- `pack_inmobiliario_contratos`: el contrato de arriendo de un inmueble con su arrendatario (`Customer` del core), su canon,
  su día de pago y sus fechas. Al marcarse vigente se crea su suscripción de plazo fijo en `pack_subscriptions` por el
  contrato público `core.subscriptions.crear_contrato` (referencia `contrato:<id>`, sin autogestión); aquí solo queda el
  `suscripcion_id` (UUID lógico, sin FK: el pack no depende de las tablas de otro pack). Único parcial: UN contrato
  vigente por inmueble (`(tenant_id, inmueble_id)` mientras esté vigente y sin borrado lógico).
- `pack_inmobiliario_contrato_cargos`: ESPEJO de los cargos del contrato, alimentado por los eventos
  `subscription.charge_created|charge_paid|past_due` (nunca se lee `pack_subscriptions_*`). Único `(tenant_id, charge_id)`:
  repetir un evento no duplica la fila.

Sin DELETE (invariante 8). Grants `SELECT, INSERT, UPDATE`. Tablas nuevas y vacías: sin reescritura. El downgrade se niega si ya hay contratos.

Revision ID: pack_inmobiliario_0008
Revises: pack_inmobiliario_0007
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "pack_inmobiliario_0008"
# Cuelga de la cabeza vigente (0007, zonas y geocache); si otra HU aterriza antes, se re-apunta al rebasar.
down_revision = "pack_inmobiliario_0007"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
INMUEBLES = "pack_inmobiliario_inmuebles"
CONTRATOS = "pack_inmobiliario_contratos"
CARGOS = "pack_inmobiliario_contrato_cargos"

ESTADOS = ("borrador", "vigente", "terminado")
ESTADOS_COBRO = ("sin_suscripcion", "al_dia", "pendiente", "en_mora")
ESTADOS_CARGO = ("pendiente", "pagado", "vencido")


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

    # ------------------------------------------------------------ contratos
    op.create_table(
        CONTRATOS,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("inmueble_id", _UUID, nullable=False),
        # UUID lógico al core (`customers`): sin FK, como `oportunidades.customer_id`; el servicio lo valida contra el negocio.
        sa.Column("arrendatario_customer_id", _UUID, nullable=False),
        sa.Column("canon", sa.Numeric(14, 2), nullable=False),
        sa.Column("moneda", sa.Text(), nullable=False, server_default="COP"),
        sa.Column("dia_pago", sa.SmallInteger(), nullable=False),
        sa.Column("fecha_inicio", sa.Date(), nullable=False),
        sa.Column("fecha_fin", sa.Date(), nullable=True),
        sa.Column("estado", sa.Text(), nullable=False, server_default="borrador"),
        # Suscripción de plazo fijo del cobro (UUID lógico a pack_subscriptions) y su referencia `contrato:<id>`.
        sa.Column("suscripcion_id", _UUID, nullable=True),
        sa.Column("referencia", sa.Text(), nullable=True),
        sa.Column("estado_cobro", sa.Text(), nullable=False, server_default="sin_suscripcion"),
        sa.Column("vigente_at", _TS, nullable=True),
        sa.Column("terminado_at", _TS, nullable=True),
        sa.Column("creado_por", _UUID, nullable=True),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "inmueble_id"],
            [f"{INMUEBLES}.tenant_id", f"{INMUEBLES}.id"],
            name="fk_pack_inmobiliario_contratos_inmueble",
        ),
        sa.CheckConstraint(f"estado IN ({_lista(ESTADOS)})", name="ck_contratos_estado"),
        sa.CheckConstraint(
            f"estado_cobro IN ({_lista(ESTADOS_COBRO)})", name="ck_contratos_estado_cobro"
        ),
        sa.CheckConstraint("canon > 0", name="ck_contratos_canon"),
        sa.CheckConstraint("dia_pago BETWEEN 1 AND 31", name="ck_contratos_dia_pago"),
        sa.CheckConstraint(
            "fecha_fin IS NULL OR fecha_fin >= fecha_inicio", name="ck_contratos_fechas"
        ),
        sa.CheckConstraint("char_length(moneda) = 3", name="ck_contratos_moneda"),
        # Un contrato en borrador no tiene suscripción: el cobro nace al marcarse vigente.
        sa.CheckConstraint(
            "estado <> 'borrador' OR suscripcion_id IS NULL", name="ck_contratos_borrador_sin_cobro"
        ),
        sa.CheckConstraint(
            "(estado = 'terminado') = (terminado_at IS NOT NULL)", name="ck_contratos_terminado"
        ),
    )
    # UN contrato vigente por inmueble (HU-INMO-23): el candado del marcado vigente.
    op.create_index(
        "uq_pack_inmobiliario_contratos_vigente",
        CONTRATOS,
        ["tenant_id", "inmueble_id"],
        unique=True,
        postgresql_where=sa.text("estado = 'vigente' AND deleted_at IS NULL"),
    )
    # Una suscripción cobra un solo contrato (y el handler de eventos resuelve por ella).
    op.create_index(
        "uq_pack_inmobiliario_contratos_suscripcion",
        CONTRATOS,
        ["tenant_id", "suscripcion_id"],
        unique=True,
        postgresql_where=sa.text("suscripcion_id IS NOT NULL AND deleted_at IS NULL"),
    )
    op.create_index(
        "ix_pack_inmobiliario_contratos_inmueble", CONTRATOS, ["tenant_id", "inmueble_id"]
    )
    op.create_index(
        "ix_pack_inmobiliario_contratos_arrendatario",
        CONTRATOS,
        ["tenant_id", "arrendatario_customer_id", "estado"],
    )
    op.create_index(
        "ix_pack_inmobiliario_contratos_tablero", CONTRATOS, ["tenant_id", "estado", "estado_cobro"]
    )
    _rls(CONTRATOS)

    # ------------------------------------------------------------ espejo de cargos
    op.create_table(
        CARGOS,
        sa.Column("id", _UUID, nullable=False),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("contrato_id", _UUID, nullable=False),
        sa.Column(
            "charge_id", _UUID, nullable=False
        ),  # id del cargo en pack_subscriptions (UUID lógico)
        sa.Column("periodo", sa.Text(), nullable=False),
        sa.Column("monto", sa.Numeric(14, 2), nullable=False),
        sa.Column("moneda", sa.Text(), nullable=False, server_default="COP"),
        sa.Column("vencimiento", sa.Date(), nullable=True),
        sa.Column("estado", sa.Text(), nullable=False, server_default="pendiente"),
        sa.Column("pagado_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "contrato_id"],
            [f"{CONTRATOS}.tenant_id", f"{CONTRATOS}.id"],
            name="fk_pack_inmobiliario_contrato_cargos_contrato",
        ),
        sa.CheckConstraint(
            f"estado IN ({_lista(ESTADOS_CARGO)})", name="ck_contrato_cargos_estado"
        ),
        sa.CheckConstraint("monto >= 0", name="ck_contrato_cargos_monto"),
        sa.CheckConstraint(
            "(estado = 'pagado') = (pagado_at IS NOT NULL)", name="ck_contrato_cargos_pago"
        ),
    )
    # Repetir un evento no duplica la fila: el upsert del handler cae aquí.
    op.create_index(
        "uq_pack_inmobiliario_contrato_cargos_cargo",
        CARGOS,
        ["tenant_id", "charge_id"],
        unique=True,
    )
    op.create_index(
        "ix_pack_inmobiliario_contrato_cargos_contrato",
        CARGOS,
        ["tenant_id", "contrato_id", "estado"],
    )
    _rls(CARGOS)


def downgrade() -> None:
    # Sin borrado físico: si ya hay contratos, revertir los destruiría.
    op.execute(
        "SET LOCAL row_security = off"
    )  # el chequeo debe ver todas las filas aunque la RLS esté forzada
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM {CONTRATOS}) THEN
                RAISE EXCEPTION 'pack_inmobiliario_0008: hay contratos; no se revierte sin respaldo';
            END IF;
        END $do$;
        """
    )
    for tabla in (CARGOS, CONTRATOS):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {tabla}")
        op.execute(f"ALTER TABLE {tabla} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {tabla} DISABLE ROW LEVEL SECURITY")
        op.drop_table(tabla)
