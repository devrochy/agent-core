"""Guardar el PDF y el XML de una factura con el perfil `factura` (ADR-0221 §15, HU-FAC-02).

El nombre físico lo pone el servidor (aleatorio): no lleva el número ni el nombre del cliente. La entrega es siempre por
un enlace firmado de `/api/v1/files/{token}` de hasta 24 h (adenda de ADR-0085); cada reenvío firma uno nuevo.
"""

from __future__ import annotations

from core.almacenamiento import StoredRef, guardar, url
from core.almacenamiento.perfiles import MIME_PDF, MIME_XML

KIND = "factura"
# Vida máxima del enlace de una factura (ADR-0085, adenda 2026-12-02).
ENLACE_TTL_S = 24 * 60 * 60


def guardar_pdf(tenant_slug: str, contenido: bytes) -> StoredRef:
    return guardar(KIND, contenido, mimetype=MIME_PDF, tenant_slug=tenant_slug)


def guardar_xml(tenant_slug: str, contenido: bytes) -> StoredRef:
    return guardar(KIND, contenido, mimetype=MIME_XML, tenant_slug=tenant_slug)


def enlace(key: str, ttl_s: int = ENLACE_TTL_S) -> str:
    """Un enlace firmado nuevo. El TTL nunca pasa de 24 h."""
    return url(key, min(max(1, ttl_s), ENLACE_TTL_S))
