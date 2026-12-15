"""Seguimiento post-visita y encuesta (HU-INMO-21, ADR-0156, design.md «Tablas» y «Crons»).

Tres columnas nullable en `pack_inmobiliario_visitas` (sin reescritura de la tabla: el default es NULL):

- `resultado_at`: cuándo se marcó la visita `realizada` o `no_asistio` (lo marca la Agenda, ver `seguimiento.py`). La encuesta
  sale `horas_encuesta_post_visita` después de ESTE momento, no de la hora de la cita.
- `encuesta_enviada_at`: la encuesta ya se emitió. Es el filtro del cron `seguimiento_post_visita` (cada 30 min): el dedupe del
  outbox evita el doble aviso, pero sin esta marca el cron la volvería a seleccionar siempre.
- `reprogramacion_ofrecida_at`: se ofreció reprogramar tras el «no asistió». Una sola vez por cliente e inmueble.

Índice parcial para el cron: solo las visitas realizadas que aún esperan su encuesta. Tabla ya con RLS forzada (0014).

Revision ID: pack_inmobiliario_0015
Revises: pack_inmobiliario_0014
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "pack_inmobiliario_0015"
# Cuelga de la cabeza vigente de feat/inmoagent al abrir el PR; si otra HU aterriza antes, quien llegue después se re-encadena
# (test_un_solo_head).
down_revision = "pack_inmobiliario_0014"
branch_labels = None
depends_on = None

VISITAS = "pack_inmobiliario_visitas"
_TS = sa.DateTime(timezone=True)
INDICE = "ix_pack_inmobiliario_visitas_encuesta_pendiente"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(VISITAS, sa.Column("resultado_at", _TS, nullable=True))
    op.add_column(VISITAS, sa.Column("encuesta_enviada_at", _TS, nullable=True))
    op.add_column(VISITAS, sa.Column("reprogramacion_ofrecida_at", _TS, nullable=True))
    op.create_index(
        INDICE,
        VISITAS,
        ["tenant_id", "resultado_at"],
        postgresql_where=sa.text("estado = 'realizada' AND encuesta_enviada_at IS NULL AND deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(INDICE, table_name=VISITAS)
    op.drop_column(VISITAS, "reprogramacion_ofrecida_at")
    op.drop_column(VISITAS, "encuesta_enviada_at")
    op.drop_column(VISITAS, "resultado_at")
