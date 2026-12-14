"""Suscripciones de plazo fijo con identidad por referencia (HU-INMO-08, ADR-0160 adenda).

Un contrato (arriendo, cuota de crédito, matrícula) cobra un valor con inicio, día de pago y fin, sin plan del
catálogo y sin que el cliente lo gestione por chat. Es aditivo:

- columnas nuevas con valor por defecto que conserva la conducta de toda suscripción existente
  (`plazo_fijo=false`, `autogestion=true`);
- `plan_id` vuelve a admitir NULL SOLO para plazo fijo (CHECK): un plan del catálogo sigue siendo obligatorio para
  toda inscripción;
- único parcial `(tenant_id, referencia_externa)`: una referencia identifica un solo contrato, también tras cancelarlo;
- `fin_de_plazo` entra a los motivos de cancelación (el contrato que llega a su fin queda `cancelada`).

Revision ID: pack_subscriptions_0017
Revises: pack_subscriptions_0016
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "pack_subscriptions_0017"
down_revision = "pack_subscriptions_0016"
branch_labels = None
depends_on = None

SUBS = "pack_subscriptions_subscriptions"
UNICO = "uq_pack_subscriptions_subs_tenant_referencia_externa"
CK_PLAN = "ck_pack_subscriptions_subs_plan_o_plazo_fijo"
CK_PLAZO = "ck_pack_subscriptions_subs_plazo_fijo_coherente"
CK_MOTIVO = "ck_pack_subscriptions_subs_motivo_cancelacion"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(SUBS, sa.Column("referencia_externa", sa.Text(), nullable=True))
    op.add_column(SUBS, sa.Column("plazo_fijo", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column(SUBS, sa.Column("autogestion", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column(SUBS, sa.Column("pack_duenio", sa.Text(), nullable=True))
    op.add_column(SUBS, sa.Column("fin", sa.DateTime(timezone=True), nullable=True))
    op.alter_column(SUBS, "plan_id", existing_type=UUID(as_uuid=True), nullable=True)
    op.create_check_constraint(CK_PLAN, SUBS, "plan_id is not null or plazo_fijo")
    op.create_check_constraint(
        CK_PLAZO,
        SUBS,
        "(plazo_fijo and referencia_externa is not null and length(btrim(referencia_externa)) > 0)"
        " or (not plazo_fijo and referencia_externa is null and fin is null and pack_duenio is null and autogestion)",
    )
    op.drop_constraint(CK_MOTIVO, SUBS, type_="check")
    op.create_check_constraint(
        CK_MOTIVO,
        SUBS,
        "motivo_cancelacion is null or motivo_cancelacion in "
        "('cliente','pago_no_recibido','reemplazada','admin','fin_de_plazo')",
    )
    op.create_index(
        UNICO,
        SUBS,
        ["tenant_id", "referencia_externa"],
        unique=True,
        postgresql_where=sa.text("referencia_externa is not null and deleted_at is null"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # Con RLS forzada, el conteo y el UPDATE solo ven todas las filas con un rol que la salta (mismo guardia que 0152).
    if not op.get_bind().execute(sa.text("select rolsuper or rolbypassrls from pg_roles where rolname = current_user")).scalar():
        raise RuntimeError("pack_subscriptions_0017: revertir exige un rol que salte RLS (superusuario o BYPASSRLS)")
    op.drop_index(UNICO, table_name=SUBS)
    op.execute(f"update {SUBS} set motivo_cancelacion = 'admin' where motivo_cancelacion = 'fin_de_plazo'")
    op.drop_constraint(CK_MOTIVO, SUBS, type_="check")
    op.create_check_constraint(
        CK_MOTIVO,
        SUBS,
        "motivo_cancelacion is null or motivo_cancelacion in ('cliente','pago_no_recibido','reemplazada','admin')",
    )
    op.drop_constraint(CK_PLAZO, SUBS, type_="check")
    op.drop_constraint(CK_PLAN, SUBS, type_="check")
    # Un contrato no tiene plan: con alguno vivo no se puede volver a NOT NULL. No se borra nada (invariante nº8).
    op.execute(
        f"""
        do $$
        declare n integer;
        begin
            select count(*) into n from {SUBS} where plan_id is null;
            if n > 0 then
                raise exception 'pack_subscriptions_0017: % suscripciones de plazo fijo sin plan; cancélalas y migra sus datos antes de revertir', n;
            end if;
        end $$;
        """
    )
    op.alter_column(SUBS, "plan_id", existing_type=UUID(as_uuid=True), nullable=False)
    for col in ("fin", "pack_duenio", "autogestion", "plazo_fijo", "referencia_externa"):
        op.drop_column(SUBS, col)
