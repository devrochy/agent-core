"""pack_invoicing: configuración del emisor, facturas y consecutivos (ADR-0221 §6, §11, §19; HU-FAC-01).

Tres tablas de NEGOCIO (invariante 1): `tenant_id`, RLS habilitada y FORZADA, policy `tenant_isolation` con `USING` y
`WITH CHECK`, y `UNIQUE (tenant_id, id)` para claves foráneas compuestas. Los grants a `app_runtime` son `SELECT,
INSERT, UPDATE`: sin `DELETE`.

- `pack_invoicing_settings`: una fila por negocio (`UNIQUE (tenant_id)`). Las credenciales del proveedor van en
  `secretos_cifrados` (AES-GCM, AAD `pack_invoicing:<tenant_id>:<id>`); `NULL` mientras el negocio no tenga proveedor.
- `pack_invoicing_invoices`: una factura por pedido (`UNIQUE (tenant_id, order_id)`). Sin `deleted_at`: documento legal
  con retención obligatoria (excepción declarada a la invariante 8, ADR-0221 §18). Un `CHECK` impide que una factura de
  transferencia esté `emitiendo` o `emitida` sin `approved_by` (§12).
- `pack_invoicing_counters`: `(tenant_id, prefix)` → último consecutivo. `pack_invoicing_next_seq(p_tenant, p_prefix)` es
  un UPSERT atómico `INVOKER` (no `SECURITY DEFINER`): el `WITH CHECK` de la RLS rechaza un `p_tenant` ajeno.

Tablas nuevas y vacías: sin reescritura ni bloqueos largos. Reversible: el downgrade se niega si ya hay facturas.

Revision ID: pack_invoicing_0001
Revises:
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "pack_invoicing_0001"
down_revision = None
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_UUID = UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
SETTINGS = "pack_invoicing_settings"
INVOICES = "pack_invoicing_invoices"
COUNTERS = "pack_invoicing_counters"

ESTADOS = (
    "esperando_datos",
    "pendiente_aprobacion",
    "emitiendo",
    "emitida",
    "rechazada",
    "requiere_revision",
    "descartada",
)


def _rls(tabla: str) -> None:
    op.execute(f"ALTER TABLE {tabla} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {tabla} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {tabla} USING (tenant_id = {RLS}) WITH CHECK (tenant_id = {RLS})"
    )
    # Mínimo privilegio: el runtime no borra.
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

    # ---------------------------------------------------------------- configuración del emisor
    op.create_table(
        SETTINGS,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("mode", sa.Text(), nullable=False, server_default=sa.text("'aprobar'")),
        sa.Column("tax_id_type", sa.Text(), nullable=True),
        sa.Column("tax_id", sa.Text(), nullable=True),
        sa.Column("legal_name", sa.Text(), nullable=True),
        sa.Column("tax_regime", sa.Text(), nullable=True),
        sa.Column("address", sa.Text(), nullable=True),
        sa.Column("billing_email", sa.Text(), nullable=True),
        sa.Column("prefix", sa.Text(), nullable=False, server_default=sa.text("'CI'")),
        sa.Column("vat_responsible", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("vat_rate", sa.Numeric(5, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("provider", sa.Text(), nullable=True),
        sa.Column("secretos_cifrados", sa.Text(), nullable=True),
        sa.Column("credential_hints", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("allow_final_consumer", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("data_deadline_hours", sa.Integer(), nullable=False, server_default=sa.text("72")),
        sa.Column("delivery_message", sa.Text(), nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("tenant_id", name="uq_pack_invoicing_settings_tenant"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_pack_invoicing_settings_tenant_id"),
        sa.CheckConstraint("mode IN ('aprobar', 'automatico')", name="ck_pack_invoicing_settings_modo"),
        sa.CheckConstraint(
            "tax_id_type IS NULL OR tax_id_type IN ('nit', 'cc', 'ce')", name="ck_pack_invoicing_settings_tipo_doc"
        ),
        sa.CheckConstraint("prefix ~ '^[A-Z0-9]{1,6}$' AND prefix <> 'SIM'", name="ck_pack_invoicing_settings_prefijo"),
        sa.CheckConstraint("vat_rate >= 0 AND vat_rate <= 100", name="ck_pack_invoicing_settings_iva"),
        sa.CheckConstraint(
            "data_deadline_hours BETWEEN 1 AND 720", name="ck_pack_invoicing_settings_plazo_datos"
        ),
        sa.CheckConstraint(
            "secretos_cifrados IS NULL OR secretos_cifrados LIKE 'gcm:v1:%'", name="ck_pack_invoicing_settings_cifrado"
        ),
        sa.CheckConstraint(
            "delivery_message IS NULL OR char_length(delivery_message) <= 500",
            name="ck_pack_invoicing_settings_mensaje",
        ),
    )
    _rls(SETTINGS)

    # ---------------------------------------------------------------- facturas
    estados = ", ".join(f"'{e}'" for e in ESTADOS)
    op.create_table(
        INVOICES,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("order_id", _UUID, nullable=False),
        sa.Column("customer_id", _UUID, nullable=False),
        sa.Column("conversation_id", _UUID, nullable=True),
        sa.Column("channel", sa.Text(), nullable=True),
        sa.Column("payment_method", sa.Text(), nullable=False),
        sa.Column("document_type", sa.Text(), nullable=True),
        sa.Column("prefix", sa.Text(), nullable=True),
        sa.Column("number", sa.Integer(), nullable=True),
        sa.Column("currency", sa.Text(), nullable=False, server_default=sa.text("'COP'")),
        sa.Column("lines", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("subtotal", sa.Numeric(14, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("discount", sa.Numeric(14, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("total", sa.Numeric(14, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("issuer", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("customer_data", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'esperando_datos'")),
        sa.Column("pending_reason", sa.Text(), nullable=True),
        sa.Column("datos_hasta", _TS, nullable=True),
        sa.Column("rejection_code", sa.Text(), nullable=True),
        sa.Column("provider_document_id", sa.Text(), nullable=True),
        sa.Column("discarded_reason", sa.Text(), nullable=True),
        sa.Column("discarded_by", _UUID, nullable=True),
        sa.Column("approved_by", _UUID, nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("intento", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("next_attempt_at", _TS, nullable=True),
        sa.Column("locked_until", _TS, nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("consultado_at", _TS, nullable=True),
        sa.Column("consulta_resultado", sa.Text(), nullable=True),
        sa.Column("pdf_key", sa.Text(), nullable=True),
        sa.Column("xml_key", sa.Text(), nullable=True),
        sa.Column("delivery_state", sa.Text(), nullable=False, server_default=sa.text("'pendiente'")),
        sa.Column("delivery_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("delivered_at", _TS, nullable=True),
        sa.Column("delivery_error", sa.Text(), nullable=True),
        sa.Column("resends", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_resend_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("tenant_id", "id", name="uq_pack_invoicing_invoices_tenant_id"),
        sa.UniqueConstraint("tenant_id", "order_id", name="uq_pack_invoicing_invoices_order"),
        sa.CheckConstraint(f"status IN ({estados})", name="ck_pack_invoicing_invoices_estado"),
        sa.CheckConstraint(
            "document_type IS NULL OR document_type IN ('factura_electronica', 'comprobante_interno', 'simulado')",
            name="ck_pack_invoicing_invoices_tipo",
        ),
        sa.CheckConstraint(
            "delivery_state IN ('pendiente', 'reintentar', 'entregada', 'fallida')",
            name="ck_pack_invoicing_invoices_entrega",
        ),
        sa.CheckConstraint("total >= 0 AND subtotal >= 0 AND discount >= 0", name="ck_pack_invoicing_invoices_montos"),
        sa.CheckConstraint(
            "NOT (payment_method = 'transferencia' AND status IN ('emitiendo', 'emitida') AND approved_by IS NULL)",
            name="ck_pack_invoicing_invoices_transferencia_aprobada",
        ),
    )
    op.create_index("ix_pack_invoicing_invoices_estado", INVOICES, ["tenant_id", "status", "created_at"])
    op.create_index("ix_pack_invoicing_invoices_cliente", INVOICES, ["tenant_id", "customer_id"])
    op.create_index(
        "uq_pack_invoicing_invoices_numero",
        INVOICES,
        ["tenant_id", "prefix", "number"],
        unique=True,
        postgresql_where=sa.text("document_type = 'comprobante_interno'"),
    )
    _rls(INVOICES)

    # ---------------------------------------------------------------- contador por (negocio, prefijo)
    op.create_table(
        COUNTERS,
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("prefix", sa.Text(), nullable=False),
        sa.Column("last_seq", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.PrimaryKeyConstraint("tenant_id", "prefix", name="pk_pack_invoicing_counters"),
    )
    _rls(COUNTERS)
    op.execute(
        f"""
        create or replace function pack_invoicing_next_seq(p_tenant uuid, p_prefix text) returns integer
        language sql
        set search_path = pg_catalog, public, pg_temp
        as $$
            insert into public.{COUNTERS} (tenant_id, prefix, last_seq)
            values (p_tenant, p_prefix, 1)
            on conflict (tenant_id, prefix) do update set last_seq = public.{COUNTERS}.last_seq + 1
            returning last_seq;
        $$;
        """
    )
    op.execute(
        """
        DO $do$
        BEGIN
            REVOKE ALL ON FUNCTION pack_invoicing_next_seq(uuid, text) FROM PUBLIC;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                GRANT EXECUTE ON FUNCTION pack_invoicing_next_seq(uuid, text) TO app_runtime;
            END IF;
        END $do$;
        """
    )


def downgrade() -> None:
    # Con FORCE el dueño de la tabla también pasa por la policy y, sin tenant, contaría 0 filas: se quita para contar de
    # verdad. Si hay facturas la excepción revierte la transacción y FORCE vuelve a estar puesto.
    op.execute(f"alter table {INVOICES} no force row level security")
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM {INVOICES}) THEN
            RAISE EXCEPTION 'hay facturas: son documentos legales con retención y no se bajan';
          END IF;
        END $$;
        """
    )
    op.execute("drop function if exists pack_invoicing_next_seq(uuid, text)")
    op.drop_table(COUNTERS)
    op.drop_table(INVOICES)
    op.drop_table(SETTINGS)
