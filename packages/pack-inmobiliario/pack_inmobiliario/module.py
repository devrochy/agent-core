"""Módulo del pack inmobiliario (ADR-0156, SPEC-28 InmoAgent).

HU-INMO-10 trae el inventario geoespacial: inmuebles, medios y asesores con RLS forzada, y el servicio
(`inventario.py`) que usan el panel (HU-INMO-11), la geocodificación (HU-INMO-12), las cercanías (HU-INMO-13) y las
oportunidades (HU-INMO-20). HU-INMO-07 suma el relevo al asesor del caso (`relevo.py`) y HU-INMO-13 los puntos de interés y
las cercanías precalculadas (dos crons). HU-INMO-12 suma las zonas, la caché de geocodificación y la herramienta `inmo_resolver_ubicacion`; HU-INMO-14 la
búsqueda `inmo_buscar` (`busqueda.py`, tabla `busquedas`); las fichas llegan con HU-INMO-17. HU-INMO-23 suma los contratos de arriendo y el
cobro del canon (`contratos.py`, `cobro.py`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

import pack_inmobiliario.jobs
import pack_inmobiliario.providers  # noqa: F401  (registra la contribución a la vista global de leads, ADR-0056)
from core.mcp.types import BaseModule, ResumenSupresion
from pack_inmobiliario import cercanias
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.skills import ArriendoSkill, BusquedaSkill, UbicacionSkill
from pack_inmobiliario.skills_analisis import EntornoSkill, PrecioSugeridoSkill

if TYPE_CHECKING:
    from core.mcp.host import MCPHost

PLUGIN_ID = "pack_inmobiliario"


class InmobiliarioModule(BaseModule):
    # Sin `tipo` mientras no haya habilidades ni tipo de agente (como pack_payments): el tipo `inmobiliaria` lo
    # define HU-INMO-30/25 junto con sus procedimientos y presets (HU-AOS-64).
    tipo = ""
    id = PLUGIN_ID
    name = "Inmobiliaria"
    version = "0.8.0"
    description = "Inventario de inmuebles con ubicación, precio y características para vender y arrendar por WhatsApp"
    display_name = "Inmobiliaria"
    category = "Inmuebles"
    min_plan = "free"
    action_summary: ClassVar[list[str]] = ["Consultar el inventario de inmuebles"]
    setup_guide = (
        "Registra tus inmuebles y asesores; el asistente los usará para buscar y mostrar. "
        "Para que responda por requisitos, políticas o reglamentos, súbelos como documentos en Conocimiento; "
        "no subas contratos firmados ni documentos con datos personales (Ley 1581)."
    )
    declared_skills: ClassVar[list[type]] = [
        UbicacionSkill,
        BusquedaSkill,
        EntornoSkill,
        ArriendoSkill,
        PrecioSugeridoSkill,
    ]  # catálogo y manifiesto (HU-INMO-12, 14, 23, 35, 33)
    grupos_de_acciones: ClassVar[dict[str, str]] = {
        "inmo_resolver_ubicacion": "ubicacion",
        "inmo_buscar": "busqueda",
        "inmo_registrar_feedback": "busqueda",
        "inmo_entorno": "entorno",
        "inmo_desplazamiento": "entorno",
        "inmo_guardar_destino": "entorno",
        "inmo_link_canon": "arriendo",
        "inmo_precio_sugerido": "precio_sugerido",
    }
    requires_config = False  # todos los campos tienen valor por defecto (como payments e invoicing)
    config_schema = InmobiliarioConfig
    # Única salida a red (ADR-0052): Overpass, para importar los puntos de interés. Igual al manifest del pyproject.
    network_allowlist: ClassVar[tuple[str, ...]] = cercanias.NETWORK

    # Menú del panel y sub-secciones de permiso (ADR-0063): quien tiene una de ellas entra a esa pantalla.
    admin_menu: ClassVar[list[dict[str, str]]] = [
        {"label": "Inventario", "path": "/inmobiliario/inventario", "section_key": "pack_inmobiliario:inventario"},
        {"label": "Captaciones", "path": "/inmobiliario/captaciones", "section_key": "pack_inmobiliario:captaciones"},
        {"label": "Oportunidades", "path": "/inmobiliario/oportunidades", "section_key": "pack_inmobiliario:oportunidades"},
        {"label": "Contratos", "path": "/inmobiliario/contratos", "section_key": "pack_inmobiliario:contratos"},
    ]
    section_keys: ClassVar[list[str]] = [
        "pack_inmobiliario:inventario",
        "pack_inmobiliario:captaciones",
        "pack_inmobiliario:oportunidades",
        "pack_inmobiliario:contratos",
    ]

    def admin_api_routes(self) -> list[Any]:
        """API admin del panel: inventario, importación, asesores y captaciones (HU-INMO-11), oportunidades (HU-INMO-20), contratos (HU-INMO-23) y el precio sugerido (HU-INMO-33)."""
        from pack_inmobiliario.admin_api import router
        from pack_inmobiliario.cma_api import router as cma
        from pack_inmobiliario.contratos_api import router as contratos
        from pack_inmobiliario.oportunidades_api import router as oportunidades

        return [router, oportunidades, contratos, cma]

    async def seed_data(self, tenant_id: Any, data: dict[str, Any]) -> list[str]:
        """Datos de ejemplo del piloto (ADR-0083): `{"piloto": "manizales"}` siembra 4 asesores y 250 inmuebles.

        Los asesores son administradores que ya existen en el negocio; `data["asesores"]` puede fijar sus ids, y si no, se
        usan los primeros del negocio. Idempotente (ver `pack_inmobiliario.seed`)."""
        import uuid

        from pack_inmobiliario.seed import administradores_del_negocio, sembrar_piloto

        if data.get("piloto") != "manizales":
            return []
        tenant = uuid.UUID(str(tenant_id))
        fijados = [uuid.UUID(str(a)) for a in data.get("asesores", [])]
        return await sembrar_piloto(tenant, fijados or await administradores_del_negocio(tenant))

    async def suprimir_titular(self, tenant_id: Any, customer_id: Any) -> ResumenSupresion:
        """Supresión de los datos de un titular (ADR-0164, HU-INMO-09): ver `pack_inmobiliario.suprimir`."""
        import uuid

        from pack_inmobiliario.suprimir import suprimir_titular

        return await suprimir_titular(uuid.UUID(str(tenant_id)), uuid.UUID(str(customer_id)))

    def on_activate(self, host: MCPHost) -> None:
        # HU-INMO-12: resolver el lugar que nombra el cliente, con confirmación. Sin registrarla en el host la tool no existe.
        host.register_skill(UbicacionSkill())
        host.register_skill(ArriendoSkill())
        # HU-INMO-14: búsqueda con filtros y geo sobre el inventario publicado.
        host.register_skill(BusquedaSkill())
        # HU-INMO-35: qué hay cerca de los inmuebles mostrados y cuánto se tarda a un destino del cliente.
        host.register_skill(EntornoSkill())
        # HU-INMO-33: precio sugerido por comparables (solo si el negocio lo comparte con el propietario).
        host.register_skill(PrecioSugeridoSkill())
        # HU-INMO-07: el relevo al asesor del caso. Suscripción con tracking (`host.subscribe`): se limpia al desactivar.
        from core.shared.events import ON_ESCALATION_TRIGGERED
        from pack_inmobiliario.relevo import al_escalar

        host.subscribe(ON_ESCALATION_TRIGGERED, al_escalar)
        # HU-INMO-23: el espejo de los cargos del contrato. El outbox los entrega en el worker, bajo el negocio del evento.
        from core.shared.events import (
            ON_SUBSCRIPTION_CHARGE_CREATED,
            ON_SUBSCRIPTION_CHARGE_PAID,
            ON_SUBSCRIPTION_PAST_DUE,
        )
        from pack_inmobiliario import cobro

        host.subscribe(ON_SUBSCRIPTION_CHARGE_CREATED, cobro.al_crearse_cargo)
        host.subscribe(ON_SUBSCRIPTION_CHARGE_PAID, cobro.al_pagarse_cargo)
        host.subscribe(ON_SUBSCRIPTION_PAST_DUE, cobro.al_vencer_cargo)
