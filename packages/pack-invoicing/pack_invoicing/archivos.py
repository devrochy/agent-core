"""Guardar el PDF y el XML de una factura con el perfil `factura` (ADR-0221 §15, HU-FAC-02).

El nombre físico lo pone el servidor (aleatorio): no lleva el número ni el nombre del cliente. La entrega es siempre por
un enlace firmado de `/api/v1/files/{token}` de hasta 24 h (adenda de ADR-0085); cada reenvío firma uno nuevo.
"""

from __future__ import annotations

from core.almacenamiento import StoredRef, guardar, key_limpia, url
from core.almacenamiento.perfiles import MIME_PDF, MIME_XML
from core.shared.tenant import get_current_tenant_id, tenant_slug

KIND = "factura"
# Vida máxima del enlace de una factura (ADR-0085, adenda 2026-12-02).
ENLACE_TTL_S = 24 * 60 * 60


async def slug_del_negocio() -> str:
    """El slug del negocio del contexto: la carpeta de un archivo nunca la decide el llamador."""
    tenant_id = get_current_tenant_id()
    slug = await tenant_slug(tenant_id) if tenant_id is not None else None
    if not slug:
        raise RuntimeError("facturación: usar dentro de tenant_scope()")
    return slug


async def guardar_pdf(contenido: bytes) -> StoredRef:
    return guardar(KIND, contenido, mimetype=MIME_PDF, tenant_slug=await slug_del_negocio())


async def guardar_xml(contenido: bytes) -> StoredRef:
    return guardar(KIND, contenido, mimetype=MIME_XML, tenant_slug=await slug_del_negocio())


def enlace(tenant_slug: str, key: str, ttl_s: int = ENLACE_TTL_S) -> str:
    """Un enlace firmado nuevo. El TTL nunca pasa de 24 h y la `key` debe ser un archivo de factura DEL negocio."""
    if not key_limpia(key) or not key.startswith(f"{tenant_slug}/facturas/"):
        raise ValueError("la key no es un archivo de factura de este negocio")
    return url(key, min(max(1, ttl_s), ENLACE_TTL_S))
