"""El comprador de la tienda no gasta la cuota de clientes ni aparece hasta que compra de verdad (HU-TDA-07, ADR-0235 §5).

- `customers.cuenta_en_cuota`: si suma en la métrica `clientes` del plan. Queda en `false` para siempre cuando ese teléfono
  ya cuenta por otro cliente.
- `customers.provisional`: comprador de la tienda sin ningún pedido confirmado ni pagado. No sale en Clientes, leads,
  segmentos ni búsqueda. Va aparte de la cuota: quien compra con un teléfono que ya cuenta sí debe verse.

Las dos son del core para que billing y las listas no conozcan Comercio. Aditiva: con un valor por defecto constante,
Postgres no reescribe la tabla; el bloqueo dura lo que tarda el cambio de catálogo.

**Reversa:** no quita las columnas. Borrarlas haría contar y mostrar a compradores que nunca compraron; subir de nuevo es
idempotente.

Revision ID: 0173
Revises: 0172
Create Date: 2026-12-27
"""

from __future__ import annotations

from alembic import op

revision = "0173"
down_revision = "0172"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE customers "
        "ADD COLUMN IF NOT EXISTS cuenta_en_cuota boolean NOT NULL DEFAULT true, "
        "ADD COLUMN IF NOT EXISTS provisional boolean NOT NULL DEFAULT false"
    )


def downgrade() -> None:
    pass
