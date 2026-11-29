"""HU-REF-16 · `referral_salud()`: edad de lo que no avanza y filas inconsistentes del programa de referidos.

Revision ID: 0166
Revises: 0165
Create Date: 2026-11-28

Las sondas de salud (ADR-0188, `core/observability/sondas.py`) miden sin `tenant_scope` y `referrals` tiene la RLS
forzada. Como `feedback_pendientes` (0163) y las funciones de 0164, es una función `SECURITY DEFINER` mínima y de solo
lectura que devuelve **una fila de números**, nunca ids, tenants ni contenido:

- `vencida_s`: segundos desde `libera_en` de la fila `en_espera` vencida más vieja. No cuenta las que esperan a
  propósito (`tope_mensual`, `tope_programa`, `sin_ciclo`, `referidor_suspendido`: ADR-0214 §14), que no son atascos;
- `regalo_pendiente_s`: segundos desde `otorgado_en` del `otorgado` más viejo con el regalo del referido `pendiente`;
- `inconsistentes`: referidos cuyo estado no coincide con el abono. Tres casos:
  `otorgado` sin abono `referral:<id>:referidor`; `en_espera`, `atribuido`, `anulado` o `rechazado` con ese abono; y
  regalo `entregado` sin abono `referral:<id>:referido` (solo si el negocio referido sigue existiendo: `purge_tenant`
  borra sus abonos y no es una inconsistencia). Un abono es inmutable y no hay abonos negativos: esto solo se arregla
  a mano (runbook `docs/runbooks/referidos.md`).

Sin ventana de tiempo: `UNIQUE (referido_tenant_id)` deja una fila por negocio en toda su vida (cientos de filas), y
una fila puede pasar a `otorgado` más de 90 días después de nacer (vigencia del pago y espera sin ciclo). El cotejo
con `credit_grants` solo usa el prefijo `tenant_id` de su índice único y recorre los abonos de ese negocio: barato a
esta escala. **Enmienda pendiente de ADR-0214:** esta es la sexta función `SECURITY DEFINER` de referidos y el ADR pide
revisar entonces la alternativa de las tablas en el tenant vendedor; el fondo no cambia (es un agregado de
observabilidad como `feedback_pendientes`, 0163, y el cotejo cruza los abonos de dos negocios). Aditiva y reversible:
solo crea la función.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0166"
down_revision = "0165"
branch_labels = None
depends_on = None

_FUNCION = "referral_salud()"
_PUEDE_SALTAR_RLS = "select rolsuper or rolbypassrls from pg_roles where rolname = current_user"


def upgrade() -> None:
    # Sin BYPASSRLS la función devolvería ceros en silencio y los gauges de salud dirían «sano».
    if not op.get_bind().execute(sa.text(_PUEDE_SALTAR_RLS)).scalar():
        raise RuntimeError("0166: el rol de migraciones no puede saltar la RLS de referrals; usa el dueño.")
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION referral_salud()
        RETURNS TABLE(vencida_s double precision, regalo_pendiente_s double precision, inconsistentes bigint)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            SELECT
              (SELECT extract(epoch FROM now() - min(r.libera_en))::double precision
                 FROM public.referrals r
                WHERE r.estado = 'en_espera' AND r.libera_en <= now()
                  AND coalesce(r.ultimo_motivo_espera, '')
                      NOT IN ('tope_mensual', 'tope_programa', 'sin_ciclo', 'referidor_suspendido')),
              (SELECT extract(epoch FROM now() - min(r.otorgado_en))::double precision
                 FROM public.referrals r
                WHERE r.estado = 'otorgado' AND r.regalo_referido_estado = 'pendiente'),
              (SELECT count(*)
                 FROM public.referrals r
                WHERE (
                    (r.estado = 'otorgado' AND NOT EXISTS (
                        SELECT 1 FROM public.credit_grants g
                         WHERE g.tenant_id = r.tenant_id AND g.origen = 'referral:' || r.id::text || ':' || 'referidor'))
                    OR (r.estado <> 'otorgado' AND EXISTS (
                        SELECT 1 FROM public.credit_grants g
                         WHERE g.tenant_id = r.tenant_id AND g.origen = 'referral:' || r.id::text || ':' || 'referidor'))
                    OR (r.regalo_referido_estado = 'entregado'
                        AND EXISTS (SELECT 1 FROM public.tenants t WHERE t.id = r.referido_tenant_id)
                        AND NOT EXISTS (
                        SELECT 1 FROM public.credit_grants g
                         WHERE g.tenant_id = r.referido_tenant_id
                           AND g.origen = 'referral:' || r.id::text || ':' || 'referido'))
                  ));
        $$;
        REVOKE ALL ON FUNCTION {_FUNCION} FROM PUBLIC;
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                GRANT EXECUTE ON FUNCTION {_FUNCION} TO app_runtime;
            END IF;
        END $do$;
        """
    )


def downgrade() -> None:
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCION}")
