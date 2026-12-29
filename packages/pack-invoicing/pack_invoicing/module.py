"""Módulo del pack de facturación por negocio (ADR-0221).

`tipo = "transversal"`: se instala en el agente que atiende los pagos (las tools llegan con HU-FAC-04). La parte del
negocio (configuración, handler de eventos, crons, bandeja) existe por DATO, no por instalación en un agente (§1): por
eso `requires_config = False`, sin esa fila el pack quedaría `detected` y el worker no registraría sus handlers.

HU-FAC-01 trae el pack, sus tres tablas, la configuración del emisor y las credenciales selladas. El handler de
`order.paid` / `order.delivered` y la emisión llegan con HU-FAC-03 y las tools con HU-FAC-04.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, ClassVar

from fastapi import APIRouter

import pack_invoicing.datos
import pack_invoicing.jobs  # noqa: F401  (registra el cron `emitir` y la tarea `emitir_factura`)
from core.datos_cliente.documento import DocumentoDelPedido
from core.mcp.types import BaseModule
from pack_invoicing.admin_api import router as admin_api_router
from pack_invoicing.bandeja_api import router as bandeja_router
from pack_invoicing.skills import FacturacionSkill

if TYPE_CHECKING:
    from core.mcp.host import MCPHost

PLUGIN_ID = "pack_invoicing"


class InvoicingModule(BaseModule):
    tipo = "transversal"
    id = PLUGIN_ID
    name = "Facturación"
    version = "0.8.1"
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
    declared_skills: ClassVar[list[type]] = [FacturacionSkill]
    # Efecto de cada acción (ADR-0190 §8) y dominio del superpoder (ADR-0203): «Facturación» es de «Formas de pago».
    grupos_de_acciones: ClassVar[dict[str, str]] = {
        "registrar_datos_fiscales_cliente": "facturacion",
        "consultar_factura": "facturacion",
        "reenviar_factura": "facturacion",
    }
    grupos_de_procedimientos: ClassVar[dict[str, str]] = {"pack_invoicing.facturacion": "formas_de_pago"}
    etiquetas_de_grupos_de_procedimientos: ClassVar[dict[str, str]] = {"formas_de_pago": "Formas de pago"}

    def on_activate(self, host: MCPHost) -> None:
        # Un solo handler por evento: `order.paid` (pago en línea o transferencia confirmada) y `order.delivered` (contra
        # entrega). NO se escucha `payment.confirmed`: facturaría dos veces el mismo pedido (ADR-0221 §3). Las tools
        # (`registrar_datos_fiscales_cliente`, `consultar_factura`, `reenviar_factura`) llegan con HU-FAC-04.
        from core.kernel.procedures import de_pack
        from core.shared.events import ON_ORDER_DELIVERED, ON_ORDER_PAID
        from pack_invoicing.afirmaciones import afirmaciones
        from pack_invoicing.handler import al_pedido_entregado, al_pedido_pagado

        host.register_skill(FacturacionSkill())
        host.register_procedures(de_pack.cargar(PLUGIN_ID))
        host.register_afirmaciones(afirmaciones)
        host.subscribe(ON_ORDER_PAID, al_pedido_pagado)
        host.subscribe(ON_ORDER_DELIVERED, al_pedido_entregado)

    async def requisitos_del_checkout(self) -> frozenset[str]:
        """Los datos fiscales solo si sin ellos no hay factura: con consumidor final permitido no se piden (ADR-0235 §11)."""
        from pack_invoicing import emisor
        from pack_invoicing.handler import FACTURA_ELECTRONICA

        vista = await emisor.obtener()
        if not vista.enabled or vista.document_kind != FACTURA_ELECTRONICA or vista.allow_final_consumer:
            return frozenset()
        return frozenset({"tipo_documento", "id_document", "email"})

    async def documento_del_pedido(self, order_id: uuid.UUID, *, enlace_s: int | None = None) -> DocumentoDelPedido | None:
        from pack_invoicing import en_pagina

        return await en_pagina.documento(order_id, enlace_s=enlace_s)

    def admin_api_routes(self) -> list[APIRouter]:
        """API de configuración de facturación para el panel (ADR-0221 §17)."""
        return [admin_api_router, bandeja_router]
