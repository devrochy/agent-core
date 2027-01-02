"""El identificador del cliente tal como lo ve el equipo del negocio.

El de un visitante del chat web (`web:<id>`) o un comprador de la tienda (`tienda:<id>`) es un dato interno del canal:
hacia afuera sale recortado (`web:cf78`), que alcanza para distinguir un chat de otro. Los demás (teléfono, correo, id de red social) salen completos. Toda
respuesta, exporte, plantilla o búsqueda que use `Customer.external_id` hacia el equipo pasa por aquí.
"""

from __future__ import annotations

from typing import Any, overload

from sqlalchemy import ColumnElement, and_, func, or_

PREFIJO_WEB = "web:"
# El panel arma «Visitante web · cf78» con los 4 caracteres que siguen al prefijo.
_VISIBLES = {p: len(p) + 4 for p in (PREFIJO_WEB, "tienda:")}


@overload
def identificador_visible(external_id: str) -> str: ...
@overload
def identificador_visible(external_id: None) -> None: ...
@overload
def identificador_visible(external_id: str | None) -> str | None: ...
def identificador_visible(external_id: str | None) -> str | None:
    """`external_id` como se muestra: recortado si es interno del canal web o de la tienda; si no, igual."""
    for prefijo, largo in _VISIBLES.items():
        if external_id and external_id.startswith(prefijo):
            return external_id[:largo]
    return external_id


def coincide_identificador(columna: Any, patron: str, *, escape: str | None = None) -> ColumnElement[bool]:
    """`columna ILIKE patron`, pero en un identificador recortado solo busca en la parte visible."""
    return and_(
        columna.ilike(patron, escape=escape),
        *(
            or_(~columna.startswith(prefijo), func.left(columna, largo).ilike(patron, escape=escape))
            for prefijo, largo in _VISIBLES.items()
        ),
    )
