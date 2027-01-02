"""`usage_ledger.kind` admite `'ayuda'` (HU-AYU-04, SPEC-64, ADR-0240 §7).

El chat de ayuda escribe su gasto con `kind = 'ayuda'` y 0 créditos: lo paga la plataforma.

Mismo patrón que 0153 y 0160: el CHECK se recrea `NOT VALID` (no escanea la tabla) y se valida en el mismo paso con
SHARE UPDATE EXCLUSIVE, que no frena escrituras. Aditiva: la lista anterior es un subconjunto.

**Rollback:** primero el código anterior, después el `downgrade`, que falla si ya hay filas `ayuda` en el ledger (es
append-only, ADR-0008): en ese caso basta con volver el código.

Revision ID: 0176
Revises: 0175
Create Date: 2027-01-01
"""

from __future__ import annotations

from alembic import op

revision = "0176"
down_revision = "0175"
branch_labels = None
depends_on = None

_KINDS = (
    "'turn','agent_run','classifier','composer','embedding','eval','generacion','vision','stt','tts','prueba_agente'"
)


def _kind(kinds: str) -> None:
    op.execute("ALTER TABLE usage_ledger DROP CONSTRAINT IF EXISTS ck_usage_kind")
    op.execute(f"ALTER TABLE usage_ledger ADD CONSTRAINT ck_usage_kind CHECK (kind IN ({kinds})) NOT VALID")
    op.execute("ALTER TABLE usage_ledger VALIDATE CONSTRAINT ck_usage_kind")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _kind(f"{_KINDS},'ayuda'")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _kind(_KINDS)
