"""`default_agent_paused` en `core_decisions.blocked_by` (enmienda 2026-12-19 de ADR-0200).

Con el agente que atiende y el de por defecto en pausa (HU-ARCH-38), el turno se cerraba con `kill_switch`:
en los registros parecía el interruptor global. El 2026-12-15 una release activa con un agente pausado como
por defecto dejó a un negocio cuatro días sin responder y nadie lo vio. Ese caso ahora tiene su propio motivo.

Aditiva: se reemplaza el CHECK por uno con el valor nuevo (como 0110). Dentro de la transacción de Alembic el
`ADD CONSTRAINT` toma un bloqueo exclusivo hasta el commit; `VALIDATE` solo lee las filas existentes.

Revision ID: 0172
Revises: 0171
Create Date: 2026-12-19
"""

from __future__ import annotations

from alembic import op

revision = "0172"
down_revision = "0171"
branch_labels = None
depends_on = None

_ANTES = (
    "'kill_switch', 'connection_paused', 'quota', 'budget', 'out_of_hours', 'escalated_conversation', "
    "'escalation_keyword'"
)
_AHORA = _ANTES + ", 'default_agent_paused'"


def _check(valores: str, *, validar: bool = True) -> None:
    op.execute("ALTER TABLE core_decisions DROP CONSTRAINT IF EXISTS core_decisions_blocked_by_check")
    op.execute(
        "ALTER TABLE core_decisions ADD CONSTRAINT core_decisions_blocked_by_check "
        f"CHECK (blocked_by IN ({valores})) NOT VALID"
    )
    if validar:
        op.execute("ALTER TABLE core_decisions VALIDATE CONSTRAINT core_decisions_blocked_by_check")


def upgrade() -> None:
    _check(_AHORA)


def downgrade() -> None:
    # Sin borrado físico (invariante 8): el CHECK anterior vuelve como NOT VALID, así las decisiones
    # `default_agent_paused` que ya existen se conservan y las filas nuevas se validan con la regla vieja.
    _check(_ANTES, validar=False)
