"""Tipos de pago del negocio y la selección de cada agente (ADR-0220, SPEC-59, HU-PAG-01).

Dos tablas de NEGOCIO con `tenant_id not null`, RLS habilitada y FORZADA (policy `nullif` de 0155) y sin DELETE
para `app_runtime` (invariante 8: la baja es `deleted_at`):

- `payment_types`: lo que el negocio ofrece para cobrar. `kind` es `contra_entrega` (uno por negocio, por defecto,
  se puede apagar y no se borra), `transferencia` (una por cuenta bancaria) o `pago_en_linea` (una por cuenta de
  pasarela, `config.cuenta_id`). `config` es JSONB que valida el servicio por `kind`; el core guarda `proof_required` y
  `ocr_enabled` de la transferencia sin interpretarlos. Un tipo solo existe completo: no hay estado «falta configurar».
  `is_default` marca el único pago en línea con el que cobra un agente sin selección y un cobro sin agente: una marca
  explícita y no la posición, para que reordenar la lista no cambie a qué cuenta entra el dinero.
- `agent_payment_selection`: los tipos que el dueño eligió para UN agente. Una fila solo si eligió; sin fila el agente
  usa el valor por defecto (todo lo activo que no es en línea y el pago en línea predeterminado). `deleted_at` vuelve
  al valor por defecto. PK `(tenant_id, agent_id)`.

Solo esquema y la fila de contra entrega de cada negocio que ya existe (`BACKFILL_CONTRA_ENTREGA`, idempotente; el alta
de un negocio nuevo la crea aparte). La MIGRACIÓN DE DATOS de los packs (cuentas Wompi de los agentes, cuentas de
transferencia, formas de pago, cuenta informativa de cobranza) es un job aparte: una migración del core no puede suponer
tablas de packs (ADR-0004).

Aditiva: tablas nuevas; el backfill toma un lock de fila por negocio solo sobre filas nuevas.
**Rollback:** el `downgrade` se niega si hay tipos distintos de contra entrega o selecciones de agentes.

Revision ID: 0168
Revises: 0167
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0168"
down_revision = "0167"
branch_labels = None
depends_on = None

_RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_TABLAS = ("payment_types", "agent_payment_selection")

# Una fila de contra entrega por negocio vivo que todavía no la tiene. Idempotente: se puede correr N veces.
BACKFILL_CONTRA_ENTREGA = """
INSERT INTO payment_types (tenant_id, kind, nombre, enabled, position)
SELECT t.id, 'contra_entrega', 'Contra entrega', true, 0
FROM tenants t
WHERE NOT EXISTS (
    SELECT 1 FROM payment_types p
    WHERE p.tenant_id = t.id AND p.kind = 'contra_entrega' AND p.deleted_at IS NULL
)
"""


def _rls(tabla: str) -> None:
    op.execute(f"ALTER TABLE {tabla} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {tabla} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {tabla}_tenant_isolation ON {tabla} "
        f"USING (tenant_id = {_RLS}) WITH CHECK (tenant_id = {_RLS})"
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


_PUEDE_SALTAR_RLS = "select rolsuper or rolbypassrls from pg_roles where rolname = current_user"


def _exigir_rol_que_salta_rls(paso: str) -> None:
    """Con la RLS forzada, un rol que no la salta ve cero filas: la guarda del downgrade pasaría en falso y el
    backfill del upgrade fallaría a medias. Se exige el dueño, como en 0063 y 0152."""
    if not op.get_bind().execute(sa.text(_PUEDE_SALTAR_RLS)).scalar():
        raise RuntimeError(f"0168 {paso}: el rol de migraciones no puede saltar la RLS; usa el dueño.")


def upgrade() -> None:
    _exigir_rol_que_salta_rls("upgrade")
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE payment_types (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          kind text NOT NULL,
          nombre text NOT NULL,
          enabled boolean NOT NULL DEFAULT true,
          is_default boolean NOT NULL DEFAULT false,
          position integer NOT NULL DEFAULT 0,
          instructions text NOT NULL DEFAULT '',
          config jsonb NOT NULL DEFAULT '{}'::jsonb,
          deleted_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT ck_payment_types_kind CHECK (kind IN ('contra_entrega', 'transferencia', 'pago_en_linea')),
          CONSTRAINT ck_payment_types_predeterminado CHECK (NOT is_default OR kind = 'pago_en_linea'),
          CONSTRAINT ck_payment_types_nombre CHECK (length(nombre) BETWEEN 1 AND 80),
          CONSTRAINT ck_payment_types_instrucciones CHECK (length(instructions) <= 500),
          CONSTRAINT ck_payment_types_position CHECK (position >= 0)
        );
        CREATE INDEX ix_payment_types_tenant_position ON payment_types (tenant_id, position) WHERE deleted_at IS NULL;
        -- Un solo contra entrega vivo por negocio.
        CREATE UNIQUE INDEX uq_payment_types_contra_entrega
          ON payment_types (tenant_id) WHERE kind = 'contra_entrega' AND deleted_at IS NULL;
        -- Un solo pago en línea predeterminado vivo por negocio.
        CREATE UNIQUE INDEX uq_payment_types_predeterminado
          ON payment_types (tenant_id) WHERE is_default AND deleted_at IS NULL;

        CREATE TABLE agent_payment_selection (
          tenant_id uuid NOT NULL,
          agent_id uuid NOT NULL,
          type_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
          deleted_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY (tenant_id, agent_id),
          FOREIGN KEY (tenant_id, agent_id) REFERENCES agents (tenant_id, id),
          CONSTRAINT ck_agent_payment_selection_lista CHECK (jsonb_typeof(type_ids) = 'array')
        );
        """
    )
    for tabla in _TABLAS:
        _rls(tabla)
    op.execute(BACKFILL_CONTRA_ENTREGA)


def downgrade() -> None:
    _exigir_rol_que_salta_rls("downgrade")
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM payment_types WHERE kind <> 'contra_entrega')
               OR EXISTS (SELECT 1 FROM agent_payment_selection) THEN
                RAISE EXCEPTION '0168: no se puede revertir, hay tipos de pago o selecciones de agentes guardados';
            END IF;
        END $do$;
        """
    )
    for tabla in reversed(_TABLAS):
        op.execute(f"DROP TABLE IF EXISTS {tabla}")
