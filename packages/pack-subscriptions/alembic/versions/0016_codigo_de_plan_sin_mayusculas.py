"""El código de un plan es único sin distinguir mayúsculas (bug #673).

`por_codigo` busca con `lower(codigo)`; con el índice único sobre el texto exacto, `basico-qa` y `BASICO-QA` convivían y
la inscripción respondía 500 (`MultipleResultsFound`). El índice pasa a ser sobre `lower(codigo)` (mismo nombre, así el
409 `codigo_duplicado` sigue reconociéndolo). Antes de crearlo, los repetidos que ya hubiera (solo por capitalización) se
desambiguan sufijando `-2`, `-3`… al más reciente, para que la migración no falle. No hay borrado físico.

Revision ID: pack_subscriptions_0016
Revises: pack_subscriptions_0015
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op

revision = "pack_subscriptions_0016"
down_revision = "pack_subscriptions_0015"
branch_labels = None
depends_on = None

PLANS = "pack_subscriptions_plans"
IDX = "uq_pack_subscriptions_plans_tenant_codigo"


def upgrade() -> None:
    op.execute(
        f"""
        update {PLANS} p set codigo = p.codigo || '-' || d.n
        from (
            select id, row_number() over (partition by tenant_id, lower(codigo) order by created_at, id) as n
            from {PLANS} where deleted_at is null
        ) d
        where p.id = d.id and d.n > 1
        """
    )
    op.drop_index(IDX, table_name=PLANS)
    op.execute(f"create unique index {IDX} on {PLANS} (tenant_id, lower(codigo)) where deleted_at is null")


def downgrade() -> None:
    op.drop_index(IDX, table_name=PLANS)
    op.create_index(IDX, PLANS, ["tenant_id", "codigo"], unique=True, postgresql_where="deleted_at is null")
