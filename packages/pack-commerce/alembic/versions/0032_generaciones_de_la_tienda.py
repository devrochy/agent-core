"""Crear la tienda con IA: los trabajos de generación y lo que falta revisar de una versión (HU-TDA-14, ADR-0235 §2 y §12).

`pack_commerce_storefront_generations` es un trabajo de IA. Una activa por negocio: lo garantiza el índice único parcial.
`called_at` se marca justo antes de llamar a la IA y es lo que cuenta para el tope diario.

En las versiones, `is_proposal`, `needs_preview` y `needs_acceptance` se escriben al crearlas y no cambian; `previewed_at`,
`accepted_at` y `accepted_by` se anotan después, y por eso son las únicas que `app_runtime` puede actualizar.

Migración aditiva: tabla nueva y columnas con valor por defecto constante (no reescribe la tabla).

Revision ID: crm_0032
Revises: crm_0031
Create Date: 2026-12-31
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "crm_0032"
down_revision = "crm_0031"
branch_labels = None
depends_on = None

RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_TS = sa.DateTime(timezone=True)
_UUID = UUID(as_uuid=True)
_T = "pack_commerce_storefront_generations"
_TIENDAS = "pack_commerce_storefronts"
_VERSIONES = "pack_commerce_storefront_versions"


def upgrade() -> None:
    op.execute("set local lock_timeout = '5s'")
    # Primero lo que más bloquea: las llaves de la tabla nueva también toman esta.
    op.execute(
        f"alter table {_VERSIONES} "
        "add column is_proposal boolean not null default false, "
        "add column needs_preview boolean not null default false, "
        "add column needs_acceptance boolean not null default false, "
        "add column previewed_at timestamptz, "
        "add column accepted_at timestamptz, "
        "add column accepted_by uuid, "
        # También en la base: el código anterior no conoce estas reglas y podría publicar lo que nadie revisó.
        f"add constraint ck_{_VERSIONES}_propuesta check (not is_proposal or first_published_at is null), "
        f"add constraint ck_{_VERSIONES}_revisada check (first_published_at is null or "
        "((not needs_preview or previewed_at is not null) and (not needs_acceptance or accepted_at is not null)))"
    )
    op.execute(f"grant update (previewed_at, accepted_at, accepted_by) on {_VERSIONES} to app_runtime")
    op.create_table(
        _T,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("tenant_id", _UUID, nullable=False),
        sa.Column("storefront_id", _UUID, nullable=False),
        sa.Column("kind", sa.Text(), nullable=False, server_default=sa.text("'crear'")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'en_cola'")),
        # Código estable de por qué falló; nunca el mensaje del proveedor.
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("idempotency_key", _UUID, nullable=False),
        # Las respuestas del dueño y, al terminar, las dos propuestas.
        sa.Column("input", JSONB, nullable=False),
        sa.Column("result", JSONB, nullable=True),
        sa.Column("base_version_id", _UUID, nullable=False),
        # Lo que eligió y el borrador que reemplazó (vacío si no había): permite volver.
        sa.Column("chosen_version_id", _UUID, nullable=True),
        sa.Column("chosen_at", _TS, nullable=True),
        sa.Column("replaced_version_id", _UUID, nullable=True),
        sa.Column("estimated_credits", sa.Integer(), nullable=False),
        sa.Column("credits", sa.Numeric(14, 2), nullable=True),
        sa.Column("started_at", _TS, nullable=True),
        sa.Column("called_at", _TS, nullable=True),
        sa.Column("finished_at", _TS, nullable=True),
        sa.Column("created_by", _UUID, nullable=True),
        sa.Column("deleted_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("status in ('en_cola','corriendo','lista','fallida')", name=f"ck_{_T}_status"),
        sa.CheckConstraint("(status = 'fallida') = (error_code is not null)", name=f"ck_{_T}_error"),
        sa.CheckConstraint("(status = 'lista') = (result is not null)", name=f"ck_{_T}_result"),
        sa.CheckConstraint("(chosen_version_id is null) = (chosen_at is null)", name=f"ck_{_T}_chosen"),
        sa.UniqueConstraint("tenant_id", "id", name=f"uq_{_T}_tenant_id"),
        sa.UniqueConstraint("tenant_id", "idempotency_key", name=f"uq_{_T}_clave"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "storefront_id"], [f"{_TIENDAS}.tenant_id", f"{_TIENDAS}.id"], name=f"fk_{_T}_tienda"
        ),
        *(
            sa.ForeignKeyConstraint(
                ["tenant_id", "storefront_id", columna],
                [f"{_VERSIONES}.tenant_id", f"{_VERSIONES}.storefront_id", f"{_VERSIONES}.id"],
                name=f"fk_{_T}_{nombre}",
            )
            for columna, nombre in (
                ("base_version_id", "base"),
                ("chosen_version_id", "elegida"),
                ("replaced_version_id", "reemplazada"),
            )
        ),
    )
    op.create_index(
        f"uq_{_T}_activa",
        _T,
        ["tenant_id"],
        unique=True,
        postgresql_where=sa.text("status in ('en_cola','corriendo') and deleted_at is null"),
    )
    op.create_index(f"ix_{_T}_tenant_created", _T, ["tenant_id", "created_at"])
    op.execute(f"alter table {_T} enable row level security")
    op.execute(f"alter table {_T} force row level security")
    op.execute(f"create policy tenant_isolation on {_T} using (tenant_id = {RLS}) with check (tenant_id = {RLS})")
    op.execute(f"revoke all on {_T} from app_runtime")
    op.execute(f"grant select, insert, update on {_T} to app_runtime")


def downgrade() -> None:
    # Reversa solo sin generaciones: quitar las marcas dejaría publicar contenido de IA que nadie revisó.
    conn = op.get_bind()
    conn.execute(sa.text("set local row_security = off"))
    if conn.execute(sa.text(f"select exists (select 1 from {_T})")).scalar():
        raise RuntimeError(f"{_T} tiene generaciones: exportarlas antes de revertir crm_0032.")
    for columna in ("accepted_by", "accepted_at", "previewed_at", "needs_acceptance", "needs_preview", "is_proposal"):
        op.drop_column(_VERSIONES, columna)
    op.execute(f"drop policy if exists tenant_isolation on {_T}")
    op.execute(f"alter table {_T} no force row level security")
    op.execute(f"alter table {_T} disable row level security")
    op.drop_table(_T)
