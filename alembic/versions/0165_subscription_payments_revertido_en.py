"""Reversa del pago de plan: `subscription_payments.revertido_en` y su lectura en el cron de referidos (HU-REF-09, ADR-0214 §10).

Hoy un pago de plan `aprobado` que el proveedor revierte (VOIDED) se ignora: `apply_payment` lo deja `aprobado` para
siempre (solo la recarga alerta). La espera del programa de referidos no vería la reversa. Esta migración guarda la
reversa **en el pago**, sin cambiar su `status` (no se toca la conciliación de hoy):

- `subscription_payments.revertido_en timestamptz NULL`: aditiva, sin default ni reescritura de la tabla (en Postgres 11+
  agregar una columna nullable es un cambio de catálogo). `app_runtime` ya tiene UPDATE a nivel tabla sobre ella.
- `referral_trabajo_pendiente` se reemplaza con `CREATE OR REPLACE` (misma firma, mismo `GRANT`): los dos `EXISTS` de un
  pago de plan que cuenta ahora piden `revertido_en IS NULL`. Un atribuido cuyo único pago fue revertido deja de salir
  como `atribuido_con_pago` y puede vencer como `atribuido_sin_pago`. Era el pendiente que 0164 dejó para esta HU.
- `referral_tenant_de(p_id)` (sexta función definer, ADR-0214 §2 «se revisa si aparece una sexta»): el master anula por
  el id de la fila y la RLS no le deja ver de quién es. Devuelve solo el `tenant_id` (patrón de `feedback_reporte_tenant`) y solo se resuelve sin `tenant_scope`:
  bajo el de un negocio no devuelve nada (el negocio referido conoce el id de la fila y no debe poder cruzar al referidor).

**Rollback:** el `downgrade` restaura la función de 0164 tal cual (antes de quitar la columna que ahora usa), borra
`referral_tenant_de` y la columna. Se pierde la marca de qué pagos se revirtieron: el código anterior vuelve a ignorarlas.

Numeración: 0165, después de `0164_referrals`.

Revision ID: 0165
Revises: 0164
Create Date: 2026-11-28
"""

from __future__ import annotations

from alembic import op

revision = "0165"
down_revision = "0164"
branch_labels = None
depends_on = None

_PENDIENTE = "referral_trabajo_pendiente(timestamptz, timestamptz, integer)"
_TENANT_DE = "referral_tenant_de(uuid)"

# `{sin_revertido}` es `AND p.revertido_en IS NULL` (esta migración) o vacío (la función de 0164).
_PLANTILLA_PENDIENTE = """
        CREATE OR REPLACE FUNCTION referral_trabajo_pendiente(
            p_ahora timestamptz, p_atribuido_antes_de timestamptz, p_limit integer
        )
        RETURNS TABLE(id uuid, tenant_id uuid, motivo text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            SELECT t.id, t.tenant_id, t.motivo
            FROM (
                SELECT r.id, r.tenant_id, 'espera_vencida'::text AS motivo, 1 AS prioridad, r.libera_en AS orden
                FROM public.referrals r
                WHERE r.estado = 'en_espera' AND r.libera_en <= p_ahora
                UNION ALL
                SELECT r.id, r.tenant_id, 'regalo_pendiente'::text, 2, r.otorgado_en
                FROM public.referrals r
                WHERE r.estado = 'otorgado' AND r.regalo_referido_estado = 'pendiente'
                UNION ALL
                SELECT r.id, r.tenant_id, 'atribuido_con_pago'::text, 3, r.created_at
                FROM public.referrals r
                WHERE r.estado = 'atribuido'
                  AND EXISTS (
                      SELECT 1 FROM public.subscription_payments p
                      WHERE p.tenant_id = r.referido_tenant_id AND p.concepto = 'plan' AND p.status = 'aprobado'
                        AND p.amount_cop > 0 AND p.deleted_at IS NULL{sin_revertido}
                  )
                UNION ALL
                SELECT r.id, r.tenant_id, 'atribuido_sin_pago'::text, 4, r.created_at
                FROM public.referrals r
                WHERE r.estado = 'atribuido' AND r.created_at < p_atribuido_antes_de
                  AND NOT EXISTS (
                      SELECT 1 FROM public.subscription_payments p
                      WHERE p.tenant_id = r.referido_tenant_id AND p.concepto = 'plan' AND p.status = 'aprobado'
                        AND p.amount_cop > 0 AND p.deleted_at IS NULL{sin_revertido}
                  )
            ) t
            ORDER BY t.prioridad, t.orden, t.id
            LIMIT least(greatest(coalesce(p_limit, 100), 1), 500);
        $$;
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE subscription_payments ADD COLUMN IF NOT EXISTS revertido_en timestamptz"
    )
    op.execute(
        _PLANTILLA_PENDIENTE.format(
            sin_revertido="\n                        AND p.revertido_en IS NULL"
        )
    )
    op.execute(
        f"""
        -- Dueño de una fila de referido por su id: solo el `tenant_id`, el contenido se lee bajo su `tenant_scope`.
        CREATE OR REPLACE FUNCTION referral_tenant_de(p_id uuid)
        RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            -- Solo sin negocio activo (la llama el master): bajo el scope de un negocio no cruza a otro.
            SELECT r.tenant_id FROM public.referrals r
            WHERE r.id = p_id AND nullif(current_setting('app.tenant_id', true), '') IS NULL;
        $$;
        REVOKE ALL ON FUNCTION {_TENANT_DE} FROM PUBLIC;
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                GRANT EXECUTE ON FUNCTION {_TENANT_DE} TO app_runtime;
            END IF;
        END $do$;
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # La función primero: usa la columna que se va a quitar.
    op.execute(_PLANTILLA_PENDIENTE.format(sin_revertido=""))
    op.execute(f"DROP FUNCTION IF EXISTS {_TENANT_DE}")
    op.execute("ALTER TABLE subscription_payments DROP COLUMN IF EXISTS revertido_en")
