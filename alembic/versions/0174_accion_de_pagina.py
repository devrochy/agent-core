"""La tarjeta que hace algo en la página del chat (HU-TDA-12, ADR-0235).

`messages.interactive` admite un cuarto `type`, `accion_de_pagina`: el asistente de la tienda propone productos y el botón
los agrega al carrito de la página, sin volver al agente. Las demás condiciones del CHECK no cambian.

Riesgo de bloqueo: igual que la 0139. Cambiar el CHECK `NOT VALID` solo toca el catálogo, con `lock_timeout` de 5 s; la
validación va aparte y no bloquea lecturas ni escrituras. Re-ejecutable.

Downgrade: revertir el código antes. Vuelve el CHECK de la 0139 `NOT VALID`; las tarjetas que existan quedan como están.

Revision ID: 0174
Revises: 0173
Create Date: 2026-12-31
"""

from __future__ import annotations

from alembic import op

revision = "0174"
down_revision = "0173"
branch_labels = None
depends_on = None

_CHECK = "ck_messages_interactive_objeto"


def _condicion(tipos: str) -> str:
    return (
        "interactive IS NULL OR ("
        "jsonb_typeof(interactive) = 'object' "
        f"AND interactive->>'type' IN ({tipos}) "
        "AND jsonb_typeof(interactive->'body') = 'string' "
        "AND direction = 'outbound' "
        "AND template_name IS NULL)"
    )


_NUEVA = _condicion("'button','list','contacto','accion_de_pagina'")
_ANTERIOR = _condicion("'button','list','contacto'")


def _reemplazar(condicion: str) -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        f"ALTER TABLE messages DROP CONSTRAINT IF EXISTS {_CHECK}, "
        f"ADD CONSTRAINT {_CHECK} CHECK ({condicion}) NOT VALID"
    )


def upgrade() -> None:
    _reemplazar(_NUEVA)
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        op.execute("SET statement_timeout = 0")
        op.execute(f"ALTER TABLE messages VALIDATE CONSTRAINT {_CHECK}")
        op.execute("RESET statement_timeout")
        op.execute("RESET lock_timeout")


def downgrade() -> None:
    """Revertir el código ANTES. El CHECK de la 0139 vuelve sin validar: no se borran ni cambian filas."""
    _reemplazar(_ANTERIOR)
