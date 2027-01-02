"""Servidor de archivos firmados (`GET /api/v1/files/{token}`, ADR-0085 enmendado).

El token lleva la `key` y su expiración, firmado con `APP_SECRET_KEY`; es la única
autorización. No se expone la ruta interna ni se lista nada.
"""

from __future__ import annotations

import mimetypes

from fastapi import APIRouter
from fastapi.responses import FileResponse

from core.almacenamiento import abrir, es_version, firmas, tipo_de
from core.api.errors import ApiError

router = APIRouter(prefix="/files", tags=["archivos"])


@router.get("/{token}")
async def serve_file(token: str) -> FileResponse:
    key = firmas.verificar(token)
    if key is None:
        raise ApiError.not_found("El enlace del archivo no es válido o venció.")
    ruta = abrir(key)
    if ruta is None:
        raise ApiError.not_found("El archivo no existe.")
    media = tipo_de(ruta.name) or mimetypes.guess_type(ruta.name)[0] or "application/octet-stream"
    headers = {"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"}
    if es_version(key):
        # Versión liviana de una foto: su URL es la misma todo el día (ADR-0085, adenda 2026-12-23).
        headers["Cache-Control"] = "private, max-age=86400"
    if "/facturas/" in f"/{key}":
        # Llevan NIT, dirección y correo del cliente (ADR-0221 §15): descarga, nunca se renderiza en el origen de la API.
        headers = {
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="documento{ruta.suffix}"',
            "Referrer-Policy": "no-referrer",
        }
    return FileResponse(ruta, media_type=media, headers=headers)
