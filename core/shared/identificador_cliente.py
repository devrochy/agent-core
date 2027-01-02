"""El identificador del cliente tal como lo ve el equipo del negocio.

El de un visitante del chat web (`web:<id>`) o un comprador de la tienda (`tienda:<id>`) es un dato interno del canal:
hacia afuera sale recortado (`web:cf78`), que alcanza para distinguir un chat de otro. Los demás (teléfono, correo, id de red social) salen completos. Toda
respuesta, exporte, plantilla o búsqueda que use `Customer.external_id` hacia el equipo pasa por aquí.
"""

from __future__ import annotations

import re
from typing import Any, overload

from sqlalchemy import ColumnElement, and_, func, or_

PREFIJO_WEB = "web:"
# El panel arma «Visitante web · cf78» con los 4 caracteres que siguen al prefijo.
_VISIBLES = {p: len(p) + 4 for p in (PREFIJO_WEB, "tienda:")}

# Un visitante del chat dentro de una página propia es `web:<superficie>:<id>` (HU-TDA-12): se muestra igual que los demás
# del chat web. Sin quitarla, todos los de la tienda se verían `web:tien`.
_SUPERFICIE = "^web:[a-z]{2,20}:"


@overload
def identificador_visible(external_id: str) -> str: ...
@overload
def identificador_visible(external_id: None) -> None: ...
@overload
def identificador_visible(external_id: str | None) -> str | None: ...
def identificador_visible(external_id: str | None) -> str | None:
    """`external_id` como se muestra: recortado si es interno del canal web o de la tienda; si no, igual."""
    external_id = re.sub(_SUPERFICIE, PREFIJO_WEB, external_id) if external_id else external_id
    for prefijo, largo in _VISIBLES.items():
        if external_id and external_id.startswith(prefijo):
            return external_id[:largo]
    return external_id


def coincide_identificador(columna: Any, patron: str, *, escape: str | None = None) -> ColumnElement[bool]:
    """`columna ILIKE patron`, pero en un identificador recortado solo busca en la parte visible."""
    sin_superficie = func.regexp_replace(columna, _SUPERFICIE, PREFIJO_WEB)
    return and_(
        sin_superficie.ilike(patron, escape=escape),
        *(
            or_(~columna.startswith(prefijo), func.left(sin_superficie, largo).ilike(patron, escape=escape))
            for prefijo, largo in _VISIBLES.items()
        ),
    )
