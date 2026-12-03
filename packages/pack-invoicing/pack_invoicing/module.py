"""Módulo del pack de facturación por negocio (ADR-0221).

`tipo = "transversal"`: se instala en el agente que atiende los pagos (las tools llegan con HU-FAC-04). La parte del
negocio (configuración, handler de eventos, crons, bandeja) existe por DATO, no por instalación en un agente (§1): por
eso `requires_config = False`, sin esa fila el pack quedaría `detected` y el worker no registraría sus handlers.

HU-FAC-01 trae el pack, sus tres tablas, la configuración del emisor y las credenciales selladas. El handler de
`order.paid` / `order.delivered` llega con HU-FAC-03 y las tools con HU-FAC-04.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from fastapi import APIRouter

from core.mcp.types import BaseModule
from pack_invoicing.admin_api import router as admin_api_router

if TYPE_CHECKING:
    from core.mcp.host import MCPHost

PLUGIN_ID = "pack_invoicing"


class InvoicingModule(BaseModule):
    tipo = "transversal"
    id = PLUGIN_ID
    name = "Facturación"
    version = "0.1.0"
    description = "Facturas y comprobantes de los pedidos pagados, con proveedor intercambiable"
    display_name = "Facturación"
    category = "Cobros"
    min_plan = "free"
    action_summary: ClassVar[list[str]] = ["Registrar datos fiscales del cliente", "Consultar y reenviar la factura"]
    setup_guide = "Registra los datos fiscales de tu negocio en Configuración > Facturación."
    # §1: la configuración vive en `pack_invoicing_settings`, no en `plugin_configs`.
    requires_config = False
    config_schema = None
    # §17: la bandeja (`pack_invoicing`) y la configuración (`pack_invoicing:config`) son secciones de permiso.
    section_keys: ClassVar[list[str]] = ["pack_invoicing:config"]

    def on_activate(self, host: MCPHost) -> None:
        # HU-FAC-01 no registra nada: el handler de `order.paid` / `order.delivered` llega con HU-FAC-03 y las tools
        # (`registrar_datos_fiscales_cliente`, `consultar_factura`, `reenviar_factura`) con HU-FAC-04.
        return None

    def admin_api_routes(self) -> list[APIRouter]:
        """API de configuración de facturación para el panel (ADR-0221 §17)."""
        return [admin_api_router]
