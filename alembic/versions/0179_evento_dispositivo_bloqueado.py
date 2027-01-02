"""`dispositivo_bloqueado` en `access_events.tipo` (ADR-0174, A-40 del ciclo de pruebas).

El historial de accesos no mostraba cuándo una persona bloquea un equipo: ningún tipo lo describía
(`dispositivo_bloqueado_usado` es el intento de entrar desde un equipo ya bloqueado).

Riesgo de bloqueo: igual que la 0178. Cambiar el CHECK `NOT VALID` solo toca el catálogo, con `lock_timeout` de 5 s; la
validación va aparte y no bloquea lecturas ni escrituras. Re-ejecutable. Va antes que el código: el evento se escribe en
la transacción del bloqueo, así que con el CHECK viejo bloquear un equipo fallaría.

Downgrade: revertir el código antes y correrlo enseguida. Los eventos `dispositivo_bloqueado` NO se borran: quedan de
baja lógica (`deleted_at`). Visibles, el código anterior responde 500 en `GET /access/events` (no conoce el tipo) y la
retención diaria falla al darlos de baja, porque un UPDATE vuelve a evaluar el CHECK aunque esté `NOT VALID`. El bloqueo
sigue en `account_devices` y en la auditoría. Un upgrade posterior no los vuelve a mostrar.

Revision ID: 0179
Revises: 0178
Create Date: 2027-01-02
"""

from __future__ import annotations

import logging

import sqlalchemy as sa

from alembic import op

revision = "0179"
down_revision = "0178"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")

_CHECK = "ck_access_events_tipo"
_ANTES = (
    "'login_fallido', 'login_bloqueado', 'dispositivo_nuevo', 'dispositivo_pendiente', 'dispositivo_aprobado', "
    "'dispositivo_bloqueado_usado', 'acceso_denegado_politica', 'dispositivo_sin_id', 'dispositivo_compartido', "
    "'politica_cambiada', 'acceso_master', 'legado_pack'"
)
_AHORA = _ANTES + ", 'dispositivo_bloqueado'"


def _reemplazar(valores: str) -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        f"ALTER TABLE access_events DROP CONSTRAINT IF EXISTS {_CHECK}, "
        f"ADD CONSTRAINT {_CHECK} CHECK (tipo IN ({valores})) NOT VALID"
    )


def upgrade() -> None:
    _reemplazar(_AHORA)
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        op.execute("SET statement_timeout = 0")
        op.execute(f"ALTER TABLE access_events VALIDATE CONSTRAINT {_CHECK}")
        op.execute("RESET statement_timeout")
        op.execute("RESET lock_timeout")


def downgrade() -> None:
    conn = op.get_bind()
    # Por negocio: `access_events` tiene RLS forzada y sin `app.tenant_id` el UPDATE no vería filas.
    for (tenant_id,) in conn.execute(sa.text("select id from tenants")).all():
        conn.execute(sa.text("select set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)})
        bajas = conn.execute(
            sa.text(
                "update access_events set deleted_at = now() "
                "where tenant_id = :tid and tipo = 'dispositivo_bloqueado' and deleted_at is null"
            ),
            {"tid": tenant_id},
        ).rowcount
        if bajas:
            log.warning("0179 downgrade tenant=%s dispositivo_bloqueado de baja logica=%d", tenant_id, bajas)
    conn.execute(sa.text("select set_config('app.tenant_id', '', true)"))
    _reemplazar(_ANTES)
