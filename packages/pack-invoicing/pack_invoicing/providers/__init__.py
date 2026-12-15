"""Fábrica de adaptadores (HU-FAC-02). Se construye UNO por llamada, con las credenciales del negocio actual.

Ninguna caché de módulo (`lru_cache`, diccionarios) guarda un adaptador ni sus credenciales: dos negocios que emiten en
paralelo en el mismo worker nunca comparten datos. Un token que se cachee va en Redis con `invoicing:tok:<tenant>:<huella>`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from core.shared.facturacion_simulada import simulado_permitido
from pack_invoicing.providers import simulado as _simulado
from pack_invoicing.providers.base import FacturacionProvider

# Nombre del proveedor → constructor(credenciales, **extra). Los adaptadores reales se suman aquí (HU del primer adaptador).
_CONSTRUCTORES: dict[str, Callable[..., FacturacionProvider]] = {
    _simulado.NOMBRE: _simulado.ProveedorSimulado,
}


class ProveedorNoDisponible(Exception):
    """El proveedor pedido no existe en este ambiente (o es el simulado donde no está permitido)."""


def proveedores_disponibles() -> list[str]:
    """Los proveedores que se le ofrecen a un negocio hoy: el simulado solo si el ambiente lo permite."""
    return sorted(n for n in _CONSTRUCTORES if n != _simulado.NOMBRE or simulado_permitido())


def construir(proveedor: str, credenciales: dict[str, str], **extra: Any) -> FacturacionProvider:
    """Un adaptador nuevo con las credenciales dadas. Lanza `ProveedorNoDisponible` si no está disponible."""
    if proveedor not in proveedores_disponibles():
        # Mismo error para «no existe» y «simulado apagado»: no se revela qué hay detrás.
        raise ProveedorNoDisponible(proveedor if proveedor in _CONSTRUCTORES else "desconocido")
    return _CONSTRUCTORES[proveedor](credenciales, **extra)
