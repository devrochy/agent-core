"""Acceso restringido a una conexión: contactos autorizados (HU-PERS-01, ADR-0228, SPEC-61).

- `channel_connections.acceso` (`publico` por defecto | `restringido`): en una conexión restringida solo escriben
  sus contactos autorizados. Es una columna enumerada y no una clave del JSONB `settings`: se lee en el camino caliente
  de cada mensaje y un CHECK impide un valor inventado. `ADD COLUMN … DEFAULT` constante es solo metadato en
  Postgres 11+; el `lock_timeout` de 5 s cubre el ACCESS EXCLUSIVE breve sobre una tabla pequeña.
- `connection_authorized_contacts`: tabla de NEGOCIO con `tenant_id`, RLS forzada y borrado lógico (invariante 8).
  La clave foránea es COMPUESTA `(tenant_id, connection_id)` (patrón de 0069): un contacto no puede apuntar a la
  conexión de otro negocio. El índice único parcial deja un solo contacto vivo por `(conexión, canal, external_id)`.
  `external_id` es el identificador que entrega el canal, sin transformar (E.164 `whatsapp:+…`, `whatsapp:<id>@lid`
  en QR, id de usuario en Telegram). `creado_por` es uuid sin FK (sale de la sesión del administrador, como
  `agents.created_by`).

Permisos de `app_runtime`: SELECT, INSERT y UPDATE. Sin DELETE: borrar es lógico. `purge_tenant` (0072) descubre las
tablas por la columna `tenant_id` y las cubre sin cambios.

**Rollback:** primero el código anterior, después el `downgrade`. Borra la tabla con sus contactos y la columna
`acceso`; las conexiones que estaban restringidas vuelven a atender a cualquiera (revisar antes de hacerlo).

Revision ID: 0170
Revises: 0169
Create Date: 2026-12-12
"""

from __future__ import annotations

from alembic import op

revision = "0170"
down_revision = "0169"
branch_labels = None
depends_on = None

_RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_TABLA = "connection_authorized_contacts"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE channel_connections
          ADD COLUMN acceso text NOT NULL DEFAULT 'publico',
          ADD CONSTRAINT ck_channel_connections_acceso CHECK (acceso IN ('publico', 'restringido'))
        """
    )
    op.execute(
        f"""
        CREATE TABLE {_TABLA} (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          connection_id uuid NOT NULL,
          canal text NOT NULL,
          external_id text NOT NULL,
          etiqueta text,
          creado_por uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          deleted_at timestamptz,
          CONSTRAINT uq_{_TABLA}_tenant_id UNIQUE (tenant_id, id),
          CONSTRAINT fk_{_TABLA}_conexion FOREIGN KEY (tenant_id, connection_id)
            REFERENCES channel_connections (tenant_id, id),
          CONSTRAINT ck_{_TABLA}_canal CHECK (canal IN ('whatsapp', 'telegram')),
          CONSTRAINT ck_{_TABLA}_external_id CHECK (length(btrim(external_id)) BETWEEN 1 AND 200),
          CONSTRAINT ck_{_TABLA}_etiqueta CHECK (etiqueta IS NULL OR length(etiqueta) <= 120)
        );
        CREATE UNIQUE INDEX uq_{_TABLA}_vivo
          ON {_TABLA} (tenant_id, connection_id, canal, external_id) WHERE deleted_at IS NULL;
        """
    )
    op.execute(f"ALTER TABLE {_TABLA} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_TABLA} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS {_TABLA}_tenant_isolation ON {_TABLA}")
    op.execute(
        f"CREATE POLICY {_TABLA}_tenant_isolation ON {_TABLA} "
        f"USING (tenant_id = {_RLS}) WITH CHECK (tenant_id = {_RLS})"
    )
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                REVOKE ALL ON {_TABLA} FROM app_runtime;
                GRANT SELECT, INSERT, UPDATE ON {_TABLA} TO app_runtime;
            END IF;
        END $do$;
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"DROP TABLE IF EXISTS {_TABLA}")
    op.execute(
        "ALTER TABLE channel_connections "
        "DROP CONSTRAINT IF EXISTS ck_channel_connections_acceso, DROP COLUMN IF EXISTS acceso"
    )
