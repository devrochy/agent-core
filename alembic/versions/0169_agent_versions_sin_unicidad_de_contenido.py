"""Las versiones de un agente pueden repetir contenido (HU-AOS-67: apagar y volver a encender una acción).

`uq_agent_versions_contenido_flujo_horario` (0145) impedía dos versiones con el mismo contenido, flujo y horario,
así que publicar v1 (encendida), v2 (apagada) y otra vez el contenido de v1 devolvía v1 y dejaba vigente v2 (todo lo
que lee «la última versión» usa `max(version)`). Ahora `publicar` solo deduplica contra la versión más reciente y
una reversión es una versión nueva. El índice conserva nombre y columnas pero deja de ser único (queda como índice de
apoyo por contenido); el número de versión sigue siendo único por `uq_agent_versions_number`.

Solo índice (sin datos): tabla pequeña, `lock_timeout` de 5 s. Sin tenant_id nuevo ni cambios de RLS.
**Rollback:** el `downgrade` vuelve a hacerlo único solo si no hay dos versiones con el mismo contenido; si las hay
(se usó la reversión), lo deja sin unicidad para no perder cuál es cuál.

Revision ID: 0169
Revises: 0168
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0169"
down_revision = "0168"
branch_labels = None
depends_on = None

_INDICE = "uq_agent_versions_contenido_flujo_horario"
_COLUMNAS = "(tenant_id, agent_id, content_hash, coalesce(flow_hash, ''), coalesce(schedule_hash, ''))"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"DROP INDEX IF EXISTS {_INDICE}")
    op.execute(f"CREATE INDEX {_INDICE} ON agent_versions {_COLUMNAS}")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    conn = op.get_bind()
    conn.execute(sa.text("SET LOCAL row_security = off"))
    repetidas = conn.execute(
        sa.text(
            "SELECT count(*) FROM (SELECT 1 FROM agent_versions GROUP BY tenant_id, agent_id, content_hash, "
            "coalesce(flow_hash, ''), coalesce(schedule_hash, '') HAVING count(*) > 1) d"
        )
    ).scalar()
    op.execute(f"DROP INDEX IF EXISTS {_INDICE}")
    unico = "" if repetidas else "UNIQUE "
    op.execute(f"CREATE {unico}INDEX {_INDICE} ON agent_versions {_COLUMNAS}")
