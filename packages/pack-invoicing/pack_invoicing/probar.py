"""«Probar conexión» (ADR-0221 §14, HU-FAC-02): valida credenciales sin guardar nada.

Llama a `validar_credenciales` del adaptador (de solo lectura): no consume número, no crea documentos y no escribe en la
base. Las credenciales llegan en el cuerpo, se usan y se descartan; el secreto no entra a logs ni a la respuesta. Hay un
límite de frecuencia por negocio y falla cerrado (sin Redis no se prueba).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from core.security import rate_limit
from core.shared.logger import get_logger
from pack_invoicing import emisor
from pack_invoicing.providers import ProveedorNoDisponible, construir
from pack_invoicing.providers.base import (
    CREDENCIALES_INVALIDAS,
    PROVEEDOR_NO_DISPONIBLE,
    ErrorProveedor,
)

log = get_logger(__name__)

# Por negocio: pocas pruebas por minuto y un tope diario.
LIMITE_MINUTO = (5, 60)
LIMITE_DIA = (50, 24 * 60 * 60)
CODIGO_LIMITE = "demasiadas_pruebas"
CODIGO_SIN_CREDENCIALES = "sin_credenciales"


@dataclass(frozen=True, slots=True)
class Prueba:
    ok: bool
    codigo: str | None = None
    espera_s: int | None = None


async def _limitado(tenant_id: uuid.UUID) -> int | None:
    for sufijo, (tope, ventana) in (("min", LIMITE_MINUTO), ("dia", LIMITE_DIA)):
        bucket = rate_limit.Bucket(f"invoicing_probar:{sufijo}:{tenant_id}", tope, ventana)
        if await rate_limit.hit(bucket, name="invoicing_probar", fail_closed=True):
            return ventana
    return None


async def probar(tenant_id: uuid.UUID, proveedor: str, credenciales: dict[str, str] | None) -> Prueba:
    """Prueba `credenciales` (o las guardadas del negocio si no se envían) contra `proveedor`. Dentro de `tenant_scope`."""
    espera = await _limitado(tenant_id)
    if espera is not None:
        return Prueba(ok=False, codigo=CODIGO_LIMITE, espera_s=espera)
    if credenciales is None:
        credenciales = await emisor.credenciales_del_proveedor()
    if not credenciales:
        return Prueba(ok=False, codigo=CODIGO_SIN_CREDENCIALES)
    try:
        adaptador = construir(proveedor, credenciales)
        resultado = await adaptador.validar_credenciales()
    except ProveedorNoDisponible:
        return Prueba(ok=False, codigo=PROVEEDOR_NO_DISPONIBLE)
    except ErrorProveedor as exc:
        return Prueba(ok=False, codigo=exc.codigo)
    except Exception:
        # Sin el mensaje ni la traza con locales: pueden llevar credenciales. Solo el hecho.
        log.warning("invoicing_probar_fallo", tenant_id=str(tenant_id), proveedor=proveedor)
        return Prueba(ok=False, codigo=PROVEEDOR_NO_DISPONIBLE)
    return Prueba(ok=resultado.ok, codigo=None if resultado.ok else (resultado.codigo or CREDENCIALES_INVALIDAS))
