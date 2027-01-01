"""Cancelación con motivo y devolución por renglón (HU-MOS-03, adenda de ADR-0230).

- En el pedido: por qué se canceló (`cancel_reason`, catálogo cerrado), quién, cuándo y la clave del intento. Nulos en
  los cancelados antes y `cancel_reason` también si lo cancela un cliente anterior de la API, que no lo manda.
- `pack_commerce_order_returns`: cada devolución, con su motivo, su valor y quién la registró. No es un reembolso.
- `pack_commerce_order_return_items`: cuánto se devolvió de cada renglón y cuánto volvió al inventario.

Columnas nulas y tablas nuevas: no hay reescritura de datos.

**Reversa:** borra las devoluciones registradas; el inventario que ya volvió no cambia. El rollback normal es el del
código, que ignora las dos cosas.

Revision ID: crm_0031
Revises: crm_0030
Create Date: 2026-12-31
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "crm_0031"
down_revision = "crm_0030"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_TS = sa.DateTime(timezone=True)
_UUID = UUID(as_uuid=True)
_PEDIDOS = "pack_commerce_orders"
_DEVOLUCIONES = "pack_commerce_order_returns"
_RENGLONES = "pack_commerce_order_return_items"
_CHECK = "ck_pack_commerce_orders_cancel_reason"
_COLUMNAS = {
    "cancel_reason": "text",
    "cancelled_by": "uuid",
    "cancelled_at": "timestamptz",
    "cancel_idempotency_key": "text",
    "cancel_request_hash": "text",
}


def _rls(table: str) -> None:
    op.execute(f"alter table {table} enable row level security")
    op.execute(f"alter table {table} force row level security")
    op.execute(
        f"create policy tenant_isolation on {table} "
        f"using (tenant_id = {RLS}) with check (tenant_id = {RLS})"
    )
    # Una devolución no se borra ni se corrige (`update`, solo para suprimir la nota y su huella): se quita lo que da 0003 por defecto.
    op.execute(f"revoke all on {table} from app_runtime")
    op.execute(f"grant select, insert on {table} to app_runtime")


def upgrade() -> None:
    op.execute("set local lock_timeout = '5s'")
    op.execute(f"alter table {_PEDIDOS} " + ", ".join(f"add column if not exists {c} {t}" for c, t in _COLUMNAS.items()))
    op.execute(
        f"alter table {_PEDIDOS} drop constraint if exists {_CHECK}, add constraint {_CHECK} "
        "check (cancel_reason in ('cliente_desistio','sin_stock','error_captura','otro')) not valid"
    )
    op.execute(f"alter table {_PEDIDOS} validate constraint {_CHECK}")
    op.create_table(
        _DEVOLUCIONES,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("order_id", _UUID, nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("created_by", _UUID, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("request_hash", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "reason in ('producto_danado','producto_equivocado','cliente_desistio','otro')",
            name="ck_pack_commerce_order_returns_reason",
        ),
        sa.CheckConstraint("amount >= 0", name="ck_pack_commerce_order_returns_amount"),
        sa.UniqueConstraint("tenant_id", "idempotency_key", name="uq_pack_commerce_order_returns_idem"),
    )
    op.create_index("ix_pack_commerce_order_returns_order", _DEVOLUCIONES, ["tenant_id", "order_id"])
    op.create_table(
        _RENGLONES,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("return_id", _UUID, nullable=False),
        sa.Column("order_item_id", _UUID, nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("restocked", sa.Integer(), nullable=True),
        sa.CheckConstraint("quantity > 0", name="ck_pack_commerce_order_return_items_quantity"),
        sa.CheckConstraint(
            "restocked between 0 and quantity", name="ck_pack_commerce_order_return_items_restocked"
        ),
        sa.UniqueConstraint("tenant_id", "return_id", "order_item_id", name="uq_pack_commerce_order_return_items_item"),
    )
    op.create_index("ix_pack_commerce_order_return_items_item", _RENGLONES, ["tenant_id", "order_item_id"])
    _rls(_DEVOLUCIONES)
    _rls(_RENGLONES)
    op.execute(f"grant update (note, request_hash) on {_DEVOLUCIONES} to app_runtime")


def downgrade() -> None:
    op.execute("set local lock_timeout = '5s'")
    op.drop_table(_RENGLONES)
    op.drop_table(_DEVOLUCIONES)
    op.execute(f"alter table {_PEDIDOS} drop constraint if exists {_CHECK}")
    op.execute(f"alter table {_PEDIDOS} " + ", ".join(f"drop column if exists {c}" for c in _COLUMNAS))
