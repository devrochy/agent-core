"""Ubicación entrante del cliente en `messages` (HU-INMO-02, ADR-0165 §1).

`messages.ubicacion jsonb`: el pin que el cliente compartió por WhatsApp
(`{"lat", "lng", "nombre", "direccion"}`). Solo lo guarda un negocio con la bandera `canal_ubicacion_entrante`. Lo escribe el consumer al
persistir el mensaje y lo lee `core.mcp.ubicacion.ultima_ubicacion`, acotado a la conversación del
`ToolContext`, al episodio y a 24 h. Sin tabla nueva: `messages` ya tiene RLS forzada con su policy
y su índice por `tenant_id`; la columna hereda ambos. La supresión por titular (HU-INMO-09) debe incluir
`UPDATE messages SET ubicacion = NULL` del titular: la columna es del core y ningún pack la limpia.

Riesgo de bloqueo: igual que la 0082. Columna nula sin default (solo catálogo, `lock_timeout` de 5 s)
y CHECK `NOT VALID` validado en su propia transacción (SHARE UPDATE EXCLUSIVE, no bloquea DML).
Todas las filas existentes tienen `ubicacion` NULL. Re-ejecutable.

Downgrade: revertir el código antes (el modelo mapea la columna). Se pierden los pines guardados.

Revision ID: 0170
Revises: 0168
Create Date: 2026-12-11
"""

from __future__ import annotations

from alembic import op

revision = "0170"
down_revision = "0168"
branch_labels = None
depends_on = None

_CHECK = "ck_messages_ubicacion_objeto"
_CONDICION = (
    "ubicacion IS NULL OR ("
    "jsonb_typeof(ubicacion) = 'object' "
    "AND jsonb_typeof(ubicacion->'lat') = 'number' "
    "AND jsonb_typeof(ubicacion->'lng') = 'number')"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS ubicacion jsonb")
    op.execute(
        f"""
        DO $$ BEGIN
          IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conname = '{_CHECK}' AND conrelid = 'public.messages'::regclass
          ) THEN
            ALTER TABLE messages ADD CONSTRAINT {_CHECK} CHECK ({_CONDICION}) NOT VALID;
          END IF;
        END $$
        """
    )
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        op.execute("SET statement_timeout = 0")
        op.execute(f"ALTER TABLE messages VALIDATE CONSTRAINT {_CHECK}")
        op.execute("RESET statement_timeout")
        op.execute("RESET lock_timeout")


def downgrade() -> None:
    """Revertir el código ANTES de bajar la migración (el modelo `Message` mapea la columna)."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"ALTER TABLE messages DROP CONSTRAINT IF EXISTS {_CHECK}, DROP COLUMN IF EXISTS ubicacion")
