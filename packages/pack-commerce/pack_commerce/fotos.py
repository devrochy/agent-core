"""URL pública de la foto de un producto (HU-CRM-01 y HU-CRM-05).

Si el producto tiene `image_key` (foto subida al controlador único, ADR-0085 enmendado), se
devuelve una URL firmada de vida corta (60 min, suficiente para que Meta la descargue al
enviar). Si no, el link externo de `image_url`. Así el panel, la APK y el agente ven siempre
una URL usable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core import almacenamiento


def key_foto_valida(key: str | None, slug: str | None = None) -> bool:
    """`True` si `key` es una foto de producto bien formada: `<slug>/productos/<archivo>`, sin
    `..` ni rutas absolutas. Con `slug` además exige que sea de ese negocio. No mira el disco.

    El nombre de una versión liviana es reservado: no es la foto de un producto."""
    if not almacenamiento.key_limpia(key) or almacenamiento.tiene_sufijo_de_version(key or ""):
        return False
    partes = (key or "").split("/")
    carpeta = almacenamiento.PERFILES["producto"].carpeta
    if len(partes) < 3 or partes[1] != carpeta:
        return False
    return slug is None or partes[0] == slug


def _key_del_negocio(product: Any, slug: str | None) -> str | None:
    """La `image_key` del producto si es de este negocio y el archivo existe. Es lo que permite firmarla: quien tiene una
    URL firmada obtiene el archivo."""
    key = getattr(product, "image_key", None)
    if not key or not slug or not key_foto_valida(key, slug):
        return None
    return key if almacenamiento.abrir(key, dentro_de=almacenamiento.carpeta_de("producto", slug)) else None


def url_foto(product: Any, slug: str | None) -> str | None:
    """URL de la foto del producto (firmada si se subió, externa si es un link). `slug` es el del negocio actual.

    Una `image_key` que no sirve (mal formada, de otro negocio o sin archivo) no se firma: se cae al link externo."""
    key = _key_del_negocio(product, slug)
    if key:
        return almacenamiento.url(key, almacenamiento.URL_TTL_CANAL)
    return (getattr(product, "image_url", None) or "").strip() or None


def url_foto_para_canal(product: Any, slug: str | None) -> str | None:
    """La foto que se envía al cliente: como `url_foto`, pero una subida en WebP o GIF sale en su copia JPEG (HU-CRM-30)."""
    key = _key_del_negocio(product, slug)
    if key is None or slug is None:
        return url_foto(product, slug)
    return almacenamiento.url_para_canal(key, dentro_de=almacenamiento.carpeta_de("producto", slug))


@dataclass(frozen=True, slots=True)
class UrlsDeFoto:
    original: str | None
    mini: str | None  # 320 px, para listas
    grande: str | None  # 1080 px, para la vitrina y la ficha


def urls_de_foto(product: Any, slug: str | None) -> UrlsDeFoto:
    """La foto y sus versiones livianas (HU-CRM-30). La versión que falte lleva la misma URL que la original."""
    original = url_foto(product, slug)
    key = _key_del_negocio(product, slug)
    if key is None or slug is None:
        return UrlsDeFoto(original, original, original)
    carpeta = almacenamiento.carpeta_de("producto", slug)
    return UrlsDeFoto(
        original,
        almacenamiento.url_version(key, almacenamiento.LADO_MINI, dentro_de=carpeta) or original,
        almacenamiento.url_version(key, almacenamiento.LADO_GRANDE, dentro_de=carpeta) or original,
    )
