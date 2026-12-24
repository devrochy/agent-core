"""Pedidos de la tienda que vencen y devuelven su stock (HU-TDA-06, ADR-0235 §2, §8 y su adenda del 2026-12-23).

- `orders.origin` admite `tienda`.
- `orders.expires_at`, `confirmed_at` y `confirmed_by`: hasta cuándo aparta stock y si el negocio ya lo confirmó.
- `orders.pago_aplicado`: identidad del pago en quien lo cobró. Distingue una reentrega de un segundo pago.
- `orders.pago_consulta`: qué hacer con la pasarela al vencer. Nulo: preguntar. `sin_respuesta`: está en revisión solo
  porque la pasarela no contestó, y se sigue preguntando. `no_llego`: una persona ya decidió, y no se pregunta más.
- `order_items.stock_repuesto`: lo que devolvió cada renglón, para volver a descontar exactamente eso.
- `pack_commerce_reservas_vencidas()`: `SECURITY DEFINER` de solo lectura. La RLS forzada daría 0 filas a quien
  pregunta por todos los negocios. Devuelve el negocio, desde cuándo está vencida su reserva más vieja y desde cuándo
  espera la que está en revisión porque la pasarela no contestó; nunca pedidos ni datos de clientes. La usan el cron, para visitar solo a quien lo necesita, y la métrica de atraso.

**Reversa:** quita solo la función. Las columnas quedan: borrar `stock_repuesto` perdería cuánto hay que volver a
descontar. Por eso subir de nuevo es idempotente.

Revision ID: crm_0027
Revises: crm_0026
Create Date: 2026-12-23
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "crm_0027"
down_revision = "crm_0026"
branch_labels = None
depends_on = None

_PUEDE_SALTAR_RLS = "select rolsuper or rolbypassrls from pg_roles where rolname = current_user"
_FUNCION = "pack_commerce_reservas_vencidas()"


def upgrade() -> None:
    if not op.get_bind().execute(sa.text(_PUEDE_SALTAR_RLS)).scalar():
        raise RuntimeError(
            f"crm_0027: el rol de migraciones no puede saltar la RLS y `{_FUNCION}` diría siempre «sin atrasos». "
            "Corre la migración con el dueño de la base."
        )
    # Todo va en una transacción: los CHECK y el índice se hacen con la tabla bloqueada, a propósito, porque tiene
    # pocos miles de filas. En una tabla grande, validar e indexar aparte (`autocommit_block`, como 0082 del core).
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE pack_commerce_orders "
        "ADD COLUMN IF NOT EXISTS expires_at timestamptz, "
        "ADD COLUMN IF NOT EXISTS confirmed_at timestamptz, "
        "ADD COLUMN IF NOT EXISTS confirmed_by uuid, "
        "ADD COLUMN IF NOT EXISTS pago_aplicado text, "
        "ADD COLUMN IF NOT EXISTS pago_consulta text"
    )
    op.execute(
        "ALTER TABLE pack_commerce_orders DROP CONSTRAINT IF EXISTS ck_pack_commerce_orders_pago_consulta, "
        "ADD CONSTRAINT ck_pack_commerce_orders_pago_consulta "
        "CHECK (pago_consulta IN ('sin_respuesta', 'no_llego')) NOT VALID"
    )
    op.execute("ALTER TABLE pack_commerce_orders VALIDATE CONSTRAINT ck_pack_commerce_orders_pago_consulta")
    op.execute("ALTER TABLE pack_commerce_order_items ADD COLUMN IF NOT EXISTS stock_repuesto integer")
    op.execute(
        "ALTER TABLE pack_commerce_orders DROP CONSTRAINT IF EXISTS ck_pack_commerce_orders_origin, "
        "ADD CONSTRAINT ck_pack_commerce_orders_origin CHECK (origin IN ('agente', 'mostrador', 'tienda')) NOT VALID"
    )
    op.execute("ALTER TABLE pack_commerce_orders VALIDATE CONSTRAINT ck_pack_commerce_orders_origin")
    # Hoy no hay ningún pedido de tienda: el índice nace vacío.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_pack_commerce_orders_tenant_vence ON pack_commerce_orders (tenant_id, expires_at) "
        "WHERE origin = 'tienda' AND status = 'abierto' AND deleted_at IS NULL"
    )
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {_FUNCION}
        RETURNS TABLE(tenant_id uuid, vencida_desde timestamptz, retenida_desde timestamptz)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            -- Sin plazo cuenta desde un día después de crearse: un pedido sin `expires_at` no puede esconderse.
            SELECT o.tenant_id,
                   min(coalesce(o.expires_at, o.created_at + interval '1 day'))
                       FILTER (WHERE o.payment_status IN ('pendiente', 'rechazado')),
                   min(coalesce(o.expires_at, o.created_at + interval '1 day'))
                       FILTER (WHERE o.payment_status = 'en_revision')
              FROM public.pack_commerce_orders o
              JOIN public.tenants t ON t.id = o.tenant_id AND t.deleted_at IS NULL
             WHERE o.origin = 'tienda' AND o.status = 'abierto' AND o.deleted_at IS NULL AND o.confirmed_at IS NULL
               AND coalesce(o.expires_at, o.created_at + interval '1 day') <= now()
               AND (
                    o.payment_status IN ('pendiente', 'rechazado')
                    -- La pasarela no contestó en un día: retiene stock hasta que conteste o decida una persona.
                    OR (o.payment_status = 'en_revision' AND o.pago_consulta = 'sin_respuesta')
               )
             GROUP BY o.tenant_id
             ORDER BY 2 NULLS LAST;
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
