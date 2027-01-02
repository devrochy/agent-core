"""El logo de la tienda (HU-TDA-03, ADR-0235 y su adenda del logo).

La configuración guarda solo el identificador: 32 caracteres del SHA-256 de la imagen ya limpia. Así subir dos veces
el mismo logo no ocupa dos veces, y ni la clave del archivo ni su carpeta salen al público.

**Un logo subido no se borra al reemplazarlo:** una versión publicada es inmutable y se puede volver a ella. Lo limita
`MAX_LOGOS` y se va con la carpeta del negocio al purgarlo. El manual de marca (HU-TDA-16) no se guarda: sus
páginas usan otro perfil, sin ruta pública, y solo mientras se leen.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from core import almacenamiento
from core.almacenamiento.metadatos import sin_metadatos
from core.almacenamiento.perfiles import PERFILES, validar
from core.onboarding import tenants_root

PERFIL = "marca"
MAX_LOGOS = 50
TIPOS = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}
_ID = re.compile(r"[0-9a-f]{32}")


class DemasiadosLogos(Exception):
    pass


def abrir(slug: str, logo_id: str) -> tuple[Path, str] | None:
    """La ruta y el tipo del logo de ese negocio, o `None` si no está."""
    if not _ID.fullmatch(logo_id):
        return None
    carpeta = almacenamiento.carpeta_de(PERFIL, slug)
    for extension, tipo in TIPOS.items():
        if ruta := almacenamiento.abrir(f"{carpeta}/{logo_id}{extension}", dentro_de=carpeta):
            return ruta, tipo
    return None


def url(slug: str, logo_id: str) -> str | None:
    """Enlace firmado de vida corta para verlo en el panel, o `None` si el archivo no está."""
    encontrado = abrir(slug, logo_id)
    return almacenamiento.url(f"{almacenamiento.carpeta_de(PERFIL, slug)}/{encontrado[0].name}") if encontrado else None


def guardar(slug: str, contenido: bytes, mimetype: str | None) -> almacenamiento.StoredRef:
    """Guarda el logo sin metadatos. Levanta `StorageInvalido` o `DemasiadosLogos`."""
    validar(PERFILES[PERFIL], mimetype, None, contenido)
    try:
        limpio = sin_metadatos(contenido)
    except ValueError as exc:
        raise almacenamiento.StorageInvalido("archivo_danado", "La imagen está dañada. Prueba con otra.") from exc
    logo_id = hashlib.sha256(limpio).hexdigest()[:32]
    if abrir(slug, logo_id) is None:
        carpeta = tenants_root() / almacenamiento.carpeta_de(PERFIL, slug)
        if carpeta.is_dir() and sum(1 for a in carpeta.iterdir() if a.suffix in TIPOS) >= MAX_LOGOS:
            raise DemasiadosLogos
    return almacenamiento.guardar(PERFIL, limpio, mimetype=mimetype, tenant_slug=slug, nombre_base=logo_id)
