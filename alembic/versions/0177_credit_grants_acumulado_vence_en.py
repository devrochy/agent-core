"""`ck_credit_grants_vence_en`: un abono `acumulado` exige `vence_en` (ADR-0209 §1 y su adenda del 2027-01-02).

El CHECK de la 0161 era `(tipo IN ('recarga', 'bonificacion') AND vence_en IS NULL) OR (tipo = 'acumulado' AND
vence_en > ciclo)`. Con un `acumulado` de `vence_en` NULL la segunda rama da NULL (`NULL > ciclo`), la condición
entera queda en NULL y Postgres la acepta: un CHECK solo rechaza FALSE. El código nunca inserta acumulados sin
vencimiento (el cierre de ciclo siempre lo calcula), pero la base no lo impedía. Esta migración lo cierra:

- `ck_credit_grants_vence_en` pasa a `(tipo IN ('recarga', 'bonificacion') AND vence_en IS NULL) OR
  (tipo = 'acumulado' AND vence_en IS NOT NULL AND vence_en > ciclo)`.

**Precheck:** antes de tocar nada, el upgrade cuenta los acumulados con `vence_en` NULL y falla con un mensaje
que dice qué hacer si los hay. El `VALIDATE` fallaría igual, pero con un error que no lo dice. Exige un rol que
salte la RLS (como la 0152): si no, contaría 0.

Mismo patrón que 0161: el CHECK se recrea `NOT VALID` y luego se valida con `VALIDATE CONSTRAINT`, con
`SET LOCAL lock_timeout` de 5 s. Cada migración corre en una transacción, así que el ACCESS EXCLUSIVE del
`DROP`/`ADD` se sostiene hasta el commit; se acepta porque `credit_grants` es chica. El conjunto nuevo es un
subconjunto del anterior y el código ya cumple la regla, así que el despliegue no tiene orden.

**Rollback:** el `downgrade` vuelve al CHECK de la 0161. Siempre es posible: toda fila que cumple el nuevo
cumple el anterior.

**Numeración:** 0177, sobre `0176_usage_ledger_ayuda` (HU-AYU-04).

Revision ID: 0177
Revises: 0176
Create Date: 2027-01-02
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0177"
down_revision = "0176"
branch_labels = None
depends_on = None

_PUEDE_SALTAR_RLS = "select rolsuper or rolbypassrls from pg_roles where rolname = current_user"

_VENCE_ANTES = (
    "(tipo IN ('recarga', 'bonificacion') AND vence_en IS NULL) OR (tipo = 'acumulado' AND vence_en > ciclo)"
)
_VENCE_AHORA = (
    "(tipo IN ('recarga', 'bonificacion') AND vence_en IS NULL) OR "
    "(tipo = 'acumulado' AND vence_en IS NOT NULL AND vence_en > ciclo)"
)


def _check(nombre: str, condicion: str) -> None:
    op.execute(f"ALTER TABLE credit_grants DROP CONSTRAINT IF EXISTS {nombre}")
    op.execute(f"ALTER TABLE credit_grants ADD CONSTRAINT {nombre} CHECK ({condicion}) NOT VALID")
    op.execute(f"ALTER TABLE credit_grants VALIDATE CONSTRAINT {nombre}")


def upgrade() -> None:
    # Con la RLS forzada, sin BYPASSRLS el precheck contaría 0 filas aunque las hubiera.
    if not op.get_bind().execute(sa.text(_PUEDE_SALTAR_RLS)).scalar():
        raise RuntimeError("0177: el rol de migraciones no puede saltar la RLS de credit_grants; usa el dueño.")
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        DO $do$
        DECLARE
            n bigint;
        BEGIN
            SELECT count(*) INTO n FROM credit_grants WHERE tipo = 'acumulado' AND vence_en IS NULL;
            IF n > 0 THEN
                RAISE EXCEPTION
                    'credit_grants tiene % abono(s) acumulado sin vence_en: la 0177 no puede subir. Complete su '
                    'vence_en (fin del último ciclo en que cuentan, ADR-0209 §1) como dueño, con el trigger '
                    'credit_grants_inmutable apagado dentro de la misma transacción, y vuelva a correr la migración.', n;
            END IF;
        END $do$;
        """
    )
    _check("ck_credit_grants_vence_en", _VENCE_AHORA)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _check("ck_credit_grants_vence_en", _VENCE_ANTES)
