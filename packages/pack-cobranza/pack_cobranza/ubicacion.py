"""Dirección y ubicación de los clientes de cobranza (HU-COB-01, SPEC-56, ADR-0154).

La dirección se escribe en texto y las coordenadas se derivan con `core.geocoding`
(LocationIQ). Es *best-effort*: si el proveedor falla o no está configurado, el cliente
se guarda igual y queda `pendiente` o `sin_ubicar`; nunca se inventan coordenadas. Una
coordenada puesta a mano (pin, GPS) gana sobre la geocodificación (`manual`).

Al proveedor solo viaja la dirección; los logs llevan el código del error, nunca el texto.
"""
from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from core.db.session import get_session
from core.geocoding import GeocodingError, consumir_cuota, disponible, geocodificar
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from pack_cobranza.models import Cliente

log = get_logger(__name__)

SIN_DIRECCION = "sin_direccion"
PENDIENTE = "pendiente"
UBICADO = "ubicado"
SIN_UBICAR = "sin_ubicar"
MANUAL = "manual"
ESTADOS = (SIN_DIRECCION, PENDIENTE, UBICADO, SIN_UBICAR, MANUAL)

# Errores del proveedor que se resuelven reintentando: el cliente queda `pendiente`.
_REINTENTABLES = {429, 502, 503, 504}


def limpiar_direccion(valor: Any) -> str | None:
    """Texto de dirección normalizado (espacios) o None si viene vacío."""
    texto = " ".join(str(valor or "").split())
    return texto or None


async def _resolver(tenant_id: uuid.UUID, direccion: str):
    """Geocodifica una dirección contando la cuota del negocio. Lanza GeocodingError."""
    await consumir_cuota(tenant_id)
    return await geocodificar(direccion)


async def geolocalizar_cliente(
    tenant_id: uuid.UUID,
    cliente: Any,
    *,
    direccion_cambio: bool,
    coordenadas_manuales: bool = False,
) -> str:
    """Actualiza `lat`/`lng` y `geo_*` del cliente a partir de su dirección.

    - `coordenadas_manuales`: la persona fijó coordenadas (pin o GPS) → `manual`.
    - Sin dirección y sin coordenadas → `sin_direccion`.
    - Dirección sin cambios y ya `ubicado` → no vuelve a llamar al proveedor.
    Devuelve el `geo_estado` resultante.
    """
    ahora = datetime.now(UTC)
    if coordenadas_manuales and cliente.lat is not None and cliente.lng is not None:
        cliente.geo_estado = MANUAL
        cliente.geo_proveedor = MANUAL
        cliente.geo_motivo = None
        cliente.geo_en = ahora
        return MANUAL

    direccion = limpiar_direccion(cliente.direccion_negocio)
    if direccion is None:
        if cliente.lat is None or cliente.lng is None:
            cliente.geo_estado = SIN_DIRECCION
            cliente.geo_motivo = None
        elif cliente.geo_estado in (None, SIN_DIRECCION):
            cliente.geo_estado = MANUAL
            cliente.geo_proveedor = MANUAL
        elif cliente.geo_estado == UBICADO and direccion_cambio:
            # Se borró la dirección que originó las coordenadas: no quedan coordenadas viejas.
            cliente.lat = cliente.lng = None
            cliente.lat_domicilio = cliente.lng_domicilio = None
            cliente.geo_estado = SIN_DIRECCION
            cliente.geo_precision = cliente.geo_proveedor = cliente.geo_en = None
        return cliente.geo_estado

    if not direccion_cambio and cliente.geo_estado in (UBICADO, MANUAL):
        return cliente.geo_estado

    if not disponible():
        cliente.geo_estado = PENDIENTE
        cliente.geo_motivo = "geocoding_no_configurado"
        return PENDIENTE

    try:
        resultado = await _resolver(tenant_id, direccion)
    except GeocodingError as exc:
        log.warning("cobranza_geocodificacion_fallida", codigo=exc.code, estado=exc.status)
        cliente.geo_estado = PENDIENTE if exc.status in _REINTENTABLES else SIN_UBICAR
        cliente.geo_motivo = exc.code
        return cliente.geo_estado

    cliente.lat = resultado.latitud
    cliente.lng = resultado.longitud
    cliente.geo_estado = UBICADO
    cliente.geo_motivo = None
    cliente.geo_precision = resultado.precision
    cliente.geo_proveedor = resultado.proveedor
    cliente.geo_en = ahora

    domicilio = limpiar_direccion(cliente.direccion_domicilio)
    if domicilio and domicilio != direccion:
        try:
            dom = await _resolver(tenant_id, domicilio)
        except GeocodingError as exc:
            log.warning("cobranza_geocodificacion_domicilio_fallida", codigo=exc.code)
        else:
            cliente.lat_domicilio = dom.latitud
            cliente.lng_domicilio = dom.longitud
    return UBICADO


async def geolocalizar_pendientes(
    tenant_id: uuid.UUID,
    *,
    cliente_ids: Sequence[uuid.UUID] | None = None,
    cartera_id: uuid.UUID | None = None,
    limite: int = 40,
) -> dict[str, int]:
    """Ubica hasta `limite` clientes `pendiente` que tienen dirección (los `sin_ubicar` ya se intentaron:
    se reintentan al editar su dirección).

    Se detiene en cuanto el proveedor devuelve un error que se resuelve esperando (cuota diaria,
    proveedor caído o sin configurar): los demás siguen `pendiente` para otro intento. Devuelve
    conteos: `ubicados`, `sin_ubicar`, `pendientes` (los que quedan por ubicar).
    """
    conteo = {"ubicados": 0, "sin_ubicar": 0, "pendientes": 0}
    if limite <= 0:
        return conteo
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            consulta = select(Cliente).where(
                Cliente.tenant_id == tenant_id,
                Cliente.deleted_at.is_(None),
                Cliente.geo_estado == PENDIENTE,
                Cliente.direccion_negocio.is_not(None),
            )
            if cliente_ids is not None:
                consulta = consulta.where(Cliente.id.in_(list(cliente_ids)))
            if cartera_id is not None:
                consulta = consulta.where(Cliente.cartera_id == cartera_id)
            clientes = list((await session.execute(consulta.order_by(Cliente.created_at))).scalars())
            detenido = False
            for cliente in clientes:
                if detenido or conteo["ubicados"] + conteo["sin_ubicar"] >= limite:
                    conteo["pendientes"] += 1
                    continue
                estado = await geolocalizar_cliente(tenant_id, cliente, direccion_cambio=True)
                if estado == UBICADO:
                    conteo["ubicados"] += 1
                elif estado == SIN_UBICAR:
                    conteo["sin_ubicar"] += 1
                else:
                    # Pendiente: cuota o proveedor; no tiene sentido seguir intentando.
                    detenido = True
                    conteo["pendientes"] += 1
    return conteo
