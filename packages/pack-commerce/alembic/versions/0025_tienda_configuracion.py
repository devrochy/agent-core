"""Tienda virtual: la tienda de cada negocio y las versiones de su configuración (HU-TDA-01, ADR-0235 §1-2).

`pack_commerce_storefronts` es la tienda (una viva por negocio) y `pack_commerce_storefront_versions` cada
configuración guardada. **Una versión no se edita**: guardar crea otra y volver atrás es publicar una anterior.
Lo garantiza el permiso: `app_runtime` solo puede actualizar la marca de primera publicación, no `config`.

El subdominio y los nombres reservados llegan con HU-TDA-04, los dominios con HU-TDA-10 y las generaciones con
IA con HU-TDA-14. Migración aditiva: tablas nuevas y vacías.

Revision ID: crm_0025
Revises: crm_0024
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "crm_0025"
down_revision = "crm_0024"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_TS = sa.DateTime(timezone=True)
_UUID = UUID(as_uuid=True)
_TIENDAS = "pack_commerce_storefronts"
_VERSIONES = "pack_commerce_storefront_versions"


def _rls(table: str) -> None:
    op.execute(f"alter table {table} enable row level security")
    op.execute(f"alter table {table} force row level security")
    op.execute(
        f"create policy tenant_isolation on {table} "
        f"using (tenant_id = {RLS}) with check (tenant_id = {RLS})"
    )


def upgrade() -> None:
    op.execute("set local lock_timeout = '5s'")
    op.create_table(
        _TIENDAS,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'borrador'")),
        sa.Column("draft_version_id", _UUID, nullable=True),
        sa.Column("published_version_id", _UUID, nullable=True),
        sa.Column("published_at", _TS, nullable=True),
        sa.Column("published_by", _UUID, nullable=True),
        # Bloqueo optimista: cada escritura exige el valor que leyó quien edita.
        sa.Column("lock_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        # Desde cuándo el negocio no tiene derecho a la tienda (mora o plan sin tienda) y qué estado recupera.
        sa.Column("ineligible_since", _TS, nullable=True),
        sa.Column("retired_from", sa.Text(), nullable=True),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint(
            "status in ('borrador','publicada','pausada','retirada')", name="ck_pack_commerce_storefronts_status"
        ),
        sa.CheckConstraint(
            "(status = 'borrador') = (published_version_id is null) "
            "and (published_version_id is null) = (published_at is null)",
            name="ck_pack_commerce_storefronts_publicada_con_version",
        ),
        sa.CheckConstraint(
            "status <> 'retirada' or ineligible_since is not null",
            name="ck_pack_commerce_storefronts_retirada_desde",
        ),
        sa.CheckConstraint(
            "(status = 'retirada') = (retired_from is not null) "
            "and (retired_from is null or retired_from in ('publicada','pausada'))",
            name="ck_pack_commerce_storefronts_retired_from",
        ),
        sa.UniqueConstraint("tenant_id", "id", name="uq_pack_commerce_storefronts_tenant_id"),
    )
    op.create_index(
        "uq_pack_commerce_storefronts_tenant_viva",
        _TIENDAS,
        ["tenant_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at is null"),
    )
    op.create_table(
        _VERSIONES,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("storefront_id", _UUID, nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("config", JSONB, nullable=False),
        sa.Column("origin", sa.Text(), nullable=False, server_default=sa.text("'manual'")),
        sa.Column("base_version_id", _UUID, nullable=True),
        sa.Column("created_by", _UUID, nullable=True),
        # Primera publicación; la vigente está en la tienda y cada una queda en la auditoría.
        sa.Column("first_published_at", _TS, nullable=True),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("origin in ('manual','ia')", name="ck_pack_commerce_storefront_versions_origin"),
        sa.CheckConstraint("number > 0", name="ck_pack_commerce_storefront_versions_number"),
        sa.CheckConstraint("jsonb_typeof(config) = 'object'", name="ck_pack_commerce_storefront_versions_config"),
        # También es el índice de la lista de versiones de una tienda.
        sa.UniqueConstraint(
            "tenant_id", "storefront_id", "number", name="uq_pack_commerce_storefront_versions_number"
        ),
        # Destino de las FK de abajo: una versión solo sirve a su tienda y a su negocio.
        sa.UniqueConstraint("tenant_id", "storefront_id", "id", name="uq_pack_commerce_storefront_versions_tienda"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "storefront_id"],
            [f"{_TIENDAS}.tenant_id", f"{_TIENDAS}.id"],
            name="fk_pack_commerce_storefront_versions_tienda",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "storefront_id", "base_version_id"],
            [f"{_VERSIONES}.tenant_id", f"{_VERSIONES}.storefront_id", f"{_VERSIONES}.id"],
            name="fk_pack_commerce_storefront_versions_base",
        ),
    )
    for columna, nombre in (("draft_version_id", "borrador"), ("published_version_id", "publicada")):
        op.create_foreign_key(
            f"fk_pack_commerce_storefronts_{nombre}",
            _TIENDAS,
            _VERSIONES,
            ["tenant_id", "id", columna],
            ["tenant_id", "storefront_id", "id"],
        )
    _rls(_TIENDAS)
    _rls(_VERSIONES)
    # Los privilegios por defecto (0003) dan `update` y `delete` completos: aquí se quitan (sin borrado físico).
    op.execute(f"revoke all on {_TIENDAS} from app_runtime")
    op.execute(f"grant select, insert, update on {_TIENDAS} to app_runtime")
    op.execute(f"revoke all on {_VERSIONES} from app_runtime")
    op.execute(f"grant select, insert on {_VERSIONES} to app_runtime")
    op.execute(f"grant update (first_published_at, updated_at) on {_VERSIONES} to app_runtime")


def downgrade() -> None:
    # Reversa solo sin tiendas: borrar las tablas perdería la configuración de los negocios en silencio.
    conn = op.get_bind()
    conn.execute(sa.text("set local row_security = off"))
    if conn.execute(sa.text(f"select exists (select 1 from {_TIENDAS})")).scalar():
        raise RuntimeError(f"{_TIENDAS} tiene tiendas: exportarlas antes de revertir crm_0025.")
    op.drop_constraint("fk_pack_commerce_storefronts_publicada", _TIENDAS, type_="foreignkey")
    op.drop_constraint("fk_pack_commerce_storefronts_borrador", _TIENDAS, type_="foreignkey")
    for tabla in (_VERSIONES, _TIENDAS):
        op.execute(f"drop policy if exists tenant_isolation on {tabla}")
        op.execute(f"alter table {tabla} no force row level security")
        op.execute(f"alter table {tabla} disable row level security")
    op.drop_table(_VERSIONES)
    op.drop_index("uq_pack_commerce_storefronts_tenant_viva", table_name=_TIENDAS)
    op.drop_table(_TIENDAS)
