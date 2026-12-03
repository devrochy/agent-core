"""HU-REF-18 · el referido llega en el formulario de alta de la landing (ADR-0214 §4 bis).

Revision ID: 0167
Revises: 0166
Create Date: 2026-12-01

Aditiva, sobre tablas que ya existen (sin tablas ni funciones nuevas):

- `referral_attributions.conversation_id` admite `NULL`: la atribución del formulario no tiene chat.
- `referral_attributions.origen` (`chat` | `formulario`, por defecto `chat`: las filas existentes quedan como están).
- CHECK `origen = 'formulario' OR conversation_id IS NOT NULL`: un chat sin conversación sigue siendo imposible.
- `referrals.via` admite `landing`.

La RLS, los GRANT por columna (el INSERT es de tabla entera; el UPDATE solo toca `estado` y `updated_at`), el índice
único de la atribución vigente y los triggers no cambian. Reversión: solo si no hay atribuciones `formulario`
(`conversation_id` no puede volver a `NOT NULL` con ellas) ni referidos `landing`; no se borra ni se reescribe nada.
"""

from __future__ import annotations

from alembic import op

revision = "0167"
down_revision = "0166"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE referral_attributions
          ALTER COLUMN conversation_id DROP NOT NULL,
          ADD COLUMN origen text NOT NULL DEFAULT 'chat',
          ADD CONSTRAINT ck_referral_attributions_origen CHECK (origen IN ('chat', 'formulario')),
          ADD CONSTRAINT ck_referral_attributions_conversacion
            CHECK (origen = 'formulario' OR conversation_id IS NOT NULL);
        ALTER TABLE referrals DROP CONSTRAINT ck_referrals_via;
        ALTER TABLE referrals
          ADD CONSTRAINT ck_referrals_via CHECK (via IN ('asistente', 'revision', 'manual', 'landing'));
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM referral_attributions WHERE origen = 'formulario')
               OR EXISTS (SELECT 1 FROM referrals WHERE via = 'landing') THEN
                RAISE EXCEPTION '0167: no se puede revertir, hay atribuciones del formulario o referidos con via landing '
                    '(no se borran ni se reescriben)';
            END IF;
        END $do$;
        ALTER TABLE referrals DROP CONSTRAINT ck_referrals_via;
        ALTER TABLE referrals ADD CONSTRAINT ck_referrals_via CHECK (via IN ('asistente', 'revision', 'manual'));
        ALTER TABLE referral_attributions
          DROP CONSTRAINT ck_referral_attributions_conversacion,
          DROP CONSTRAINT ck_referral_attributions_origen,
          DROP COLUMN origen,
          ALTER COLUMN conversation_id SET NOT NULL;
        """
    )
