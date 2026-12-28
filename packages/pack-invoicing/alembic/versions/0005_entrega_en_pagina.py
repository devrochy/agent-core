"""pack_invoicing: entrega en la página del pedido (ADR-0235 §11, HU-TDA-08).

Una venta de la tienda sin conversación no se manda por el chat: el comprador descarga su documento desde la página del
pedido. `delivery_state` gana el valor `en_pagina`. Solo cambia el `CHECK`: no reescribe la tabla.
"""

from __future__ import annotations

from alembic import op

revision = "pack_invoicing_0005"
down_revision = "pack_invoicing_0004"
branch_labels = None
depends_on = None

INVOICES = "pack_invoicing_invoices"
CHECK = "ck_pack_invoicing_invoices_entrega"
ANTES = "'pendiente', 'reintentar', 'entregada', 'fallida'"


def _check(estados: str) -> None:
    op.drop_constraint(CHECK, INVOICES, type_="check")
    op.create_check_constraint(CHECK, INVOICES, f"delivery_state IN ({estados})")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _check(f"{ANTES}, 'en_pagina'")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # Como las habría dejado la versión anterior.
    op.execute(
        f"UPDATE {INVOICES} SET delivery_state = 'fallida', delivery_error = 'sin_conversacion' WHERE delivery_state = 'en_pagina'"
    )
    _check(ANTES)
