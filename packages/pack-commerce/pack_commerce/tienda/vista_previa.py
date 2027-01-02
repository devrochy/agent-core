"""El enlace para ver una versión sin publicarla (HU-TDA-11, ADR-0235 §4.8).

Una tienda que nunca se publicó no tiene dirección: la vista previa usa una reservada, `vista-previa`, y el permiso viaja
en un token firmado con propósito, negocio, tienda, versión y vencimiento. Quien tenga el enlace ve **esa** versión hasta
que venza; no abre otra, ni sirve para comprar. La firma no se guarda: todo lo demás se revisa en cada visita.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from core.almacenamiento import firmas

from . import direccion

SUBDOMINIO = "vista-previa"
DURA_S = 3600
# Distingue este token de los que abren archivos, que se firman con la misma clave.
_PROPOSITO = "tienda.vista_previa"


@dataclass(frozen=True)
class Permiso:
    tenant_id: uuid.UUID
    tienda_id: uuid.UUID
    version_id: uuid.UUID


def enlace(permiso: Permiso) -> tuple[str, datetime]:
    """La URL de la vista previa y hasta cuándo abre."""
    vence = int(time.time()) + DURA_S
    partes = (_PROPOSITO, permiso.tenant_id.hex, permiso.tienda_id.hex, permiso.version_id.hex)
    token = firmas.firmar_hasta(":".join(partes), vence)
    return f"{direccion.url_de(SUBDOMINIO)}/{token}", datetime.fromtimestamp(vence, UTC)


def leer(token: str) -> Permiso | None:
    """El permiso del token, o `None` si no es de una vista previa, está alterado o venció."""
    proposito, *ids = (firmas.verificar(token) or "").split(":")
    if proposito != _PROPOSITO or len(ids) != 3:
        return None
    try:
        return Permiso(*(uuid.UUID(hex=i) for i in ids))
    except ValueError:
        return None
