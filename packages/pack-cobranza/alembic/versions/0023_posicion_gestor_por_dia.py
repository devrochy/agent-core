"""Índice de las posiciones del gestor por día (HU-COB-11, SPEC-57).

El mapa de gestores en campo y el recorrido de hoy leen las posiciones desde la medianoche del
negocio. El único índice era `(tenant_id, cartera_id)`, así que cada sondeo del panel (cada 30 s)
recorría todo el histórico. Con `(tenant_id, registrada_en)` cada lectura toca solo las filas de hoy.

`CREATE INDEX CONCURRENTLY` (no bloquea las escrituras de la APK) fuera de la transacción; si un
intento anterior dejó el índice INVALID, se borra y se crea de nuevo (patrón de la 0071 del core).

Revision ID: pack_cobranza_0023
Revises: pack_cobranza_0022
Create Date: 2026-12-18
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "pack_cobranza_0023"
down_revision = "pack_cobranza_0022"
branch_labels = None
depends_on = None

_INDICE = "ix_pack_cobranza_posicion_gestor_tenant_registrada"
_TABLA = "pack_cobranza_posicion_gestor"
_COLUMNAS = "(tenant_id, registrada_en)"


def _estado_del_indice() -> bool | None:
    """`None` si no existe, `False` si quedó INVALID, `True` si está listo."""
    fila = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT i.indisvalid, pg_get_indexdef(i.indexrelid) FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :nombre"
            ),
            {"nombre": _INDICE},
        )
        .first()
    )
    if fila is None:
        return None
    valido, definicion = fila
    if valido and f"USING btree {_COLUMNAS}" not in definicion:
        raise RuntimeError(f"Ya existe un índice {_INDICE} distinto del esperado: {definicion}")
    return bool(valido)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        estado = _estado_del_indice()
        if estado:
            return
        if estado is False:  # quedó INVALID de un CONCURRENTLY interrumpido
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDICE}")
        op.execute(f"CREATE INDEX CONCURRENTLY {_INDICE} ON {_TABLA} {_COLUMNAS}")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDICE}")
