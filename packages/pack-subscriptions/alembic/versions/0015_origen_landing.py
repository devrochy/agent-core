"""El origen `landing` de la inscripción (HU-UX-06, ADR-0215).

El alta pública desde la landing inscribe con `origen='landing'`. El CHECK de 0010 solo admitía `agente` y `panel`;
se reemplaza por uno que suma `landing`. Es aditivo: las filas existentes siguen cumpliéndolo y el cambio no
bloquea escrituras más que el instante de validar la restricción nueva.

Revision ID: pack_subscriptions_0015
Revises: pack_subscriptions_0014
Create Date: 2026-11-29
"""

from __future__ import annotations

from alembic import op

revision = "pack_subscriptions_0015"
down_revision = "pack_subscriptions_0014"
branch_labels = None
depends_on = None

SUBS = "pack_subscriptions_subscriptions"
CK = "ck_pack_subscriptions_subs_origen"


def upgrade() -> None:
    op.drop_constraint(CK, SUBS, type_="check")
    op.create_check_constraint(CK, SUBS, "origen in ('agente','panel','landing')")


def downgrade() -> None:
    # Una fila `landing` impediría recrear el CHECK viejo: se pasan a `panel` (mismo criterio de «sin chat»).
    op.execute(f"update {SUBS} set origen = 'panel' where origen = 'landing'")
    op.drop_constraint(CK, SUBS, type_="check")
    op.create_check_constraint(CK, SUBS, "origen in ('agente','panel')")
