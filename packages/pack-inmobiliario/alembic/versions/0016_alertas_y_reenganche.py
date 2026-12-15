"""Alertas de coincidencias y reenganche de leads (HU-INMO-22, ADR-0156, design.md «Crons»).

Dos columnas nullable sobre tablas que ya existen y ya tienen RLS forzada (0006 y 0013); sin tabla nueva ni reescritura:

- `perfiles_busqueda.alertas_revisadas_at`: marca de agua de la alerta. El cron `alertas_coincidencias` cruza cada perfil con
  `alertas_activas` solo con los inmuebles publicados DESPUÉS de esta marca y la avanza al terminar. `NULL` = el cliente activó las
  alertas pero aún no se cruzó (la activación la fija en «ahora»: solo recibe lo que se publique desde entonces).
- `oportunidades.reenganche_at`: cuándo se emitió el reenganche. Vale solo si es posterior a `ultima_actividad_at`: cada
  enfriamiento se reengancha UNA vez y, si el lead vuelve a moverse y se enfría de nuevo, otra.

Índices parciales para los dos crons (solo las filas que les interesan).

Revision ID: pack_inmobiliario_0016
Revises: pack_inmobiliario_0015
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "pack_inmobiliario_0016"
# Cuelga de la cabeza vigente de feat/inmoagent al abrir el PR (0015, HU-INMO-21); si otra HU aterriza antes, quien llegue
# después se re-encadena (test_un_solo_head).
down_revision = "pack_inmobiliario_0015"
branch_labels = None
depends_on = None

PERFILES = "pack_inmobiliario_perfiles_busqueda"
OPORTUNIDADES = "pack_inmobiliario_oportunidades"
_TS = sa.DateTime(timezone=True)
IX_ALERTAS = "ix_pack_inmobiliario_perfiles_alertas"
IX_REENGANCHE = "ix_pack_inmobiliario_oportunidades_abiertas_actividad"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(PERFILES, sa.Column("alertas_revisadas_at", _TS, nullable=True))
    op.add_column(OPORTUNIDADES, sa.Column("reenganche_at", _TS, nullable=True))
    op.create_index(
        IX_ALERTAS,
        PERFILES,
        ["tenant_id", "alertas_revisadas_at"],
        postgresql_where=sa.text("alertas_activas AND estado = 'activo' AND deleted_at IS NULL"),
    )
    op.create_index(
        IX_REENGANCHE,
        OPORTUNIDADES,
        ["tenant_id", "ultima_actividad_at"],
        postgresql_where=sa.text("cerrada_at IS NULL AND deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(IX_REENGANCHE, table_name=OPORTUNIDADES)
    op.drop_index(IX_ALERTAS, table_name=PERFILES)
    op.drop_column(OPORTUNIDADES, "reenganche_at")
    op.drop_column(PERFILES, "alertas_revisadas_at")
