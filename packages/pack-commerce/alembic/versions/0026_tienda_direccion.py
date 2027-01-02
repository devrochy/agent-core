"""Tienda virtual: la dirección de cada tienda (HU-TDA-04, ADR-0235 y su adenda del 2026-12-23).

- `storefront_reserved_names`: **Tabla de SISTEMA (sin RLS)**, ADR-0235 §2. Todo nombre tomado alguna vez, sin
  `tenant_id` ni datos del negocio. La clave primaria es el único global y la purga de un negocio no la toca, así que
  nadie hereda la dirección de otro. `app_runtime` solo lee e inserta.
- `pack_commerce_storefront_subdomains`: las direcciones de cada tienda, con una sola vigente.
- `storefront_resolve(p_subdominio)`: `SECURITY DEFINER` con el molde de `webchat_resolve` (0159).

Las tiendas que ya se publicaron reciben el slug de su negocio, que era su dirección. Un slug que no sirve se omite en
vez de abortar: abortar impediría arrancar la API, y esa tienda toma dirección al volver a publicar.

**Reversa:** quita solo la función. Las tablas quedan, porque borrarlas soltaría nombres ya repartidos; por eso subir
de nuevo es idempotente. Con la imagen anterior, cada tienda abre por el slug de su negocio.

Revision ID: crm_0026
Revises: crm_0025
Create Date: 2026-12-23
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "crm_0026"
down_revision = "crm_0025"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_TS = sa.DateTime(timezone=True)
_UUID = UUID(as_uuid=True)
_NOMBRES = "storefront_reserved_names"
_DIRECCIONES = "pack_commerce_storefront_subdomains"

_PUEDE_SALTAR_RLS = "select rolsuper or rolbypassrls from pg_roles where rolname = current_user"

_RESOLVER = """
CREATE OR REPLACE FUNCTION storefront_resolve(p_subdominio text)
RETURNS TABLE(tenant_id uuid, storefront_id uuid, status text, subdominio text)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT s.tenant_id, s.id, s.status, v.name
      FROM public.pack_commerce_storefront_subdomains d
      JOIN public.pack_commerce_storefronts s
        ON s.tenant_id = d.tenant_id AND s.id = d.storefront_id AND s.deleted_at IS NULL
      JOIN public.pack_commerce_storefront_subdomains v
        ON v.tenant_id = s.tenant_id AND v.storefront_id = s.id AND v.is_current AND v.deleted_at IS NULL
      JOIN public.tenants t
        ON t.id = s.tenant_id AND t.status = 'active' AND t.deleted_at IS NULL
     WHERE d.name = p_subdominio
       AND d.deleted_at IS NULL;
$$;
REVOKE ALL ON FUNCTION storefront_resolve(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION storefront_resolve(text) TO app_runtime;
"""

# Copia fija de lo que ya se rechazaba como dirección (HU-TDA-02): la regla viva está en `tienda/direccion.py`.
_RESERVADOS = "admin api app correo mail panel solvershub static test tienda tienda-test www"

_ASIGNAR_SLUG = f"""
with posibles as (
    select s.tenant_id, s.id as storefront_id, t.slug as name
      from pack_commerce_storefronts s
      join tenants t on t.id = s.tenant_id
     where s.published_version_id is not null
       and s.deleted_at is null
       and t.slug ~ '^[a-z0-9]([a-z0-9-]{{0,61}}[a-z0-9])?$'
       and t.slug <> all(string_to_array('{_RESERVADOS}', ' '))
       and not exists (select 1 from {_DIRECCIONES} d where d.tenant_id = s.tenant_id and d.storefront_id = s.id)
), tomados as (
    insert into {_NOMBRES} (name) select name from posibles on conflict do nothing returning name
)
select p.tenant_id, p.storefront_id, p.name from posibles p join tomados using (name)
"""


def upgrade() -> None:
    conn = op.get_bind()
    if not conn.execute(sa.text(_PUEDE_SALTAR_RLS)).scalar():
        raise RuntimeError(
            "crm_0026: el rol de migraciones no es superusuario ni tiene BYPASSRLS. `storefront_resolve` vería 0 filas "
            "por la RLS forzada. Corre la migración con el dueño de la base."
        )
    op.execute("set local lock_timeout = '5s'")
    op.create_table(
        _NOMBRES,
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        if_not_exists=True,
    )
    op.create_table(
        _DIRECCIONES,
        sa.Column("id", _UUID, primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("storefront_id", _UUID, nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("is_current", sa.Boolean(), nullable=False),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        # Único global, también contra las borradas: una dirección lleva a una sola tienda (excepción de ADR-0235 §2).
        sa.UniqueConstraint("name", name="uq_pack_commerce_storefront_subdomains_name"),
        sa.CheckConstraint(
            "name ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'", name="ck_pack_commerce_storefront_subdomains_name"
        ),
        sa.ForeignKeyConstraint(["name"], [f"{_NOMBRES}.name"], name="fk_pack_commerce_storefront_subdomains_name"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "storefront_id"],
            ["pack_commerce_storefronts.tenant_id", "pack_commerce_storefronts.id"],
            name="fk_pack_commerce_storefront_subdomains_tienda",
        ),
        if_not_exists=True,
    )
    op.create_index(
        "ix_pack_commerce_storefront_subdomains_tienda", _DIRECCIONES, ["tenant_id", "storefront_id"], if_not_exists=True
    )
    op.create_index(
        "uq_pack_commerce_storefront_subdomains_vigente",
        _DIRECCIONES,
        ["tenant_id", "storefront_id"],
        unique=True,
        postgresql_where=sa.text("is_current and deleted_at is null"),
        if_not_exists=True,
    )
    op.execute(f"alter table {_DIRECCIONES} enable row level security")
    op.execute(f"alter table {_DIRECCIONES} force row level security")
    op.execute(f"drop policy if exists tenant_isolation on {_DIRECCIONES}")
    op.execute(
        f"create policy tenant_isolation on {_DIRECCIONES} using (tenant_id = {RLS}) with check (tenant_id = {RLS})"
    )
    # Los privilegios por defecto (0003) dan `update` y `delete` completos: aquí se quitan. Un nombre no se cambia.
    op.execute(f"revoke all on {_NOMBRES} from app_runtime")
    op.execute(f"grant select, insert on {_NOMBRES} to app_runtime")
    op.execute(f"revoke all on {_DIRECCIONES} from app_runtime")
    op.execute(f"grant select, insert on {_DIRECCIONES} to app_runtime")
    op.execute(f"grant update (is_current, updated_at) on {_DIRECCIONES} to app_runtime")
    op.execute(_RESOLVER)
    for tenant_id, storefront_id, name in conn.execute(sa.text(_ASIGNAR_SLUG)).all():
        conn.execute(
            sa.text(
                f"insert into {_DIRECCIONES} (tenant_id, storefront_id, name, is_current) values (:t, :s, :n, true)"
            ),
            {"t": tenant_id, "s": storefront_id, "n": name},
        )


def downgrade() -> None:
    op.execute("drop function if exists storefront_resolve(text)")
