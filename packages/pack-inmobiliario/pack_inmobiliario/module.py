"""Módulo del pack inmobiliario (ADR-0156, SPEC-28 InmoAgent).

HU-INMO-10 trae el inventario geoespacial: inmuebles, medios y asesores con RLS forzada, y el servicio
(`inventario.py`) que usan el panel (HU-INMO-11), la geocodificación (HU-INMO-12), las cercanías (HU-INMO-13) y las
oportunidades (HU-INMO-20). HU-INMO-07 suma el relevo al asesor del caso (`relevo.py`) y HU-INMO-13 los puntos de interés y
las cercanías precalculadas (dos crons). HU-INMO-12 suma las zonas, la caché de geocodificación y la herramienta `inmo_resolver_ubicacion`; HU-INMO-14 la
búsqueda `inmo_buscar` (`busqueda.py`, tabla `busquedas`); HU-INMO-17 la ficha `inmo_ver_ficha` (`ficha.py`) y las afirmaciones
para el verificador del core (`afirmaciones.py`). HU-INMO-23 suma los contratos de arriendo y el
cobro del canon (`contratos.py`, `cobro.py`). HU-INMO-19 suma las visitas con el asesor del inmueble (`visitas.py`, tabla `visitas`, sobre la agenda del core). HU-INMO-21 suma el seguimiento tras la visita y la encuesta (`seguimiento.py`, aviso declarado `inmobiliario.visita_encuesta`, cron `seguimiento_post_visita`). HU-INMO-24 suma la mora (aviso al asesor y al propietario) y el incremento anual
del canon (`ajustes.py`, avisos declarados `inmobiliario.contrato_en_mora` y `inmobiliario.canon_ajuste_notificado`). HU-INMO-22 suma las alertas de coincidencias y el reenganche de leads
(`alertas.py`, avisos de marketing `inmobiliario.alerta_coincidencia` e `inmobiliario.reenganche_lead`, crons `alertas_coincidencias` y `reenganche_leads`, tool `inmo_activar_alertas`).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel

import pack_inmobiliario.jobs
import pack_inmobiliario.providers  # noqa: F401  (registra la contribución a la vista global de leads, ADR-0056)
from core.events.aviso_registry import AvisoDeclarado
from core.mcp.types import BaseModule, ResumenSupresion
from core.qa.contrato_datos import ContextoDeNegocio, FormaDeDatos, RegistroSembrado
from pack_inmobiliario import cercanias
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.skills import ArriendoSkill, BusquedaSkill, UbicacionSkill
from pack_inmobiliario.skills_analisis import EntornoSkill, PrecioSugeridoSkill
from pack_inmobiliario.skills_captacion import CaptacionSkill
from pack_inmobiliario.skills_visitas import VisitasSkill

if TYPE_CHECKING:
    from core.mcp.host import MCPHost

PLUGIN_ID = "pack_inmobiliario"


class _InmuebleAviso(BaseModel):
    codigo: str


class _MoraAviso(BaseModel):
    desde: str
    moneda: str


class AvisoContratoEnMora(BaseModel):
    """Aviso al PROPIETARIO (nunca al arrendatario: su cobro es de pack-subscriptions, en horario legal). Solo el código del
    inmueble y la fecha: ni la dirección exacta ni datos del arrendatario."""

    customer_id: uuid.UUID
    contrato_id: uuid.UUID
    charge_id: uuid.UUID
    inmueble: _InmuebleAviso
    mora: _MoraAviso


class _AjusteAviso(BaseModel):
    canon_anterior: str
    canon_nuevo: str
    fecha_efectiva: str


class AvisoCanonAjusteNotificado(BaseModel):
    """Aviso ESCRITO al arrendatario del incremento anual: es contractual, no de cobranza."""

    customer_id: uuid.UUID
    ajuste_id: uuid.UUID
    inmueble: _InmuebleAviso
    ajuste: _AjusteAviso


class _InmuebleTitulo(BaseModel):
    titulo: str


class AvisoVisitaEncuesta(BaseModel):
    """Encuesta al cliente tras la visita (HU-INMO-21): solo el título del inmueble, nunca la dirección exacta."""

    customer_id: uuid.UUID
    visita_id: uuid.UUID
    inmueble: _InmuebleTitulo


class _InmuebleAlerta(BaseModel):
    titulo: str
    barrio: str
    precio: str


class AvisoAlertaCoincidencia(BaseModel):
    """Alerta de marketing (HU-INMO-22): un inmueble nuevo que cumple la búsqueda guardada del cliente. Solo título, barrio y
    precio: ni la dirección exacta ni coordenadas."""

    customer_id: uuid.UUID
    perfil_id: uuid.UUID
    inmueble_id: uuid.UUID
    inmueble: _InmuebleAlerta


class AvisoReenganche(BaseModel):
    """Reenganche de marketing (HU-INMO-22) de una oportunidad sin actividad. `ciclo` identifica el enfriamiento (la última
    actividad): cada uno se reengancha una vez."""

    customer_id: uuid.UUID
    oportunidad_id: uuid.UUID
    ciclo: str


class _InmueblePrecioBajo(BaseModel):
    titulo: str
    barrio: str
    precio_anterior: str
    precio: str


class AvisoPrecioBajo(BaseModel):
    """Aviso de marketing (HU-INMO-39): un inmueble que le interesó al cliente bajó de precio. `cambio_id` es la última fila del
    historial que lo causó. Solo título, barrio y precios formateados: nunca la dirección exacta."""

    customer_id: uuid.UUID
    inmueble_id: uuid.UUID
    cambio_id: uuid.UUID
    inmueble: _InmueblePrecioBajo


AVISOS: list[AvisoDeclarado] = [
    AvisoDeclarado(
        evento="inmobiliario.contrato_en_mora",
        esquema=AvisoContratoEnMora,
        variables={
            "cliente.nombre": "Nombre del propietario",
            "inmueble.codigo": "Código del inmueble",
            "mora.desde": "Fecha desde la que el canon está sin pagar",
        },
        clave_idempotencia="{contrato_id}:{charge_id}",
        texto_respaldo="texto_mora_propietario",
    ),
    AvisoDeclarado(
        evento="inmobiliario.canon_ajuste_notificado",
        esquema=AvisoCanonAjusteNotificado,
        variables={
            "cliente.nombre": "Nombre del arrendatario",
            "inmueble.codigo": "Código del inmueble",
            "ajuste.canon_anterior": "Canon actual",
            "ajuste.canon_nuevo": "Canon nuevo",
            "ajuste.fecha_efectiva": "Fecha desde la que rige el canon nuevo",
        },
        clave_idempotencia="{ajuste_id}",
        texto_respaldo="texto_ajuste_canon",
    ),
    AvisoDeclarado(
        evento="inmobiliario.visita_encuesta",
        esquema=AvisoVisitaEncuesta,
        variables={
            "cliente.nombre": "Nombre del cliente que visitó",
            "inmueble.titulo": "Título del inmueble visitado",
        },
        clave_idempotencia="{visita_id}",
        texto_respaldo="texto_encuesta_post_visita",
    ),
    # HU-INMO-22: marketing con opt-in (HU-CHAN-03). El core pide consentimiento, plan, tope semanal y plantilla MARKETING.
    AvisoDeclarado(
        evento="inmobiliario.alerta_coincidencia",
        esquema=AvisoAlertaCoincidencia,
        variables={
            "cliente.nombre": "Nombre del cliente",
            "inmueble.titulo": "Título del inmueble nuevo",
            "inmueble.barrio": "Barrio o zona del inmueble",
            "inmueble.precio": "Precio o canon, ya con formato",
        },
        clave_idempotencia="{perfil_id}:{inmueble_id}",
        texto_respaldo="texto_alerta_coincidencia",
        categoria="marketing",
        tope_semanal="alertas_max_por_semana",
    ),
    AvisoDeclarado(
        evento="inmobiliario.reenganche_lead",
        esquema=AvisoReenganche,
        variables={"cliente.nombre": "Nombre del cliente que se enfrió"},
        clave_idempotencia="{oportunidad_id}:{ciclo}",
        texto_respaldo="texto_reenganche",
        categoria="marketing",
        tope_semanal="alertas_max_por_semana",
    ),
    # HU-INMO-39: marketing. La plantilla de Meta `precio_bajo_para_ti` solo se declara aquí (cada negocio la crea y la mapea).
    AvisoDeclarado(
        evento="inmobiliario.precio_bajo",
        esquema=AvisoPrecioBajo,
        variables={
            "cliente.nombre": "Nombre del cliente",
            "inmueble.titulo": "Título del inmueble",
            "inmueble.barrio": "Barrio o zona del inmueble",
            "inmueble.precio_anterior": "Precio o canon anterior, ya con formato",
            "inmueble.precio": "Precio o canon nuevo, ya con formato",
        },
        clave_idempotencia="{customer_id}:{cambio_id}",
        texto_respaldo="texto_precio_bajo",
        categoria="marketing",
        tope_semanal="alertas_max_por_semana",
    ),
]


# Versión del pack: única fuente (el `pyproject.toml` la lee de aquí). Cambiar el contenido del pack exige subirla
# (ADR-0118 §1); si choca con develop, `python scripts/resolver_versiones.py` la resuelve.
VERSION = "0.25.2"


class InmobiliarioModule(BaseModule):
    # Pack de especialidad: `tipo_de_agente.json` declara el tipo `inmobiliaria` (HU-INMO-43). Los procedimientos y los
    # especialistas llegan con HU-INMO-29/30 (HU-AOS-64).
    tipo = "especialidad"  # ADR-0190 §1; declara el tipo `inmobiliaria` (HU-INMO-43)
    id = PLUGIN_ID
    name = "Inmobiliaria"
    version = VERSION
    objetos_de_cierre = ("visita",)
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
        CaptacionSkill,
        VisitasSkill,
    ]  # catálogo y manifiesto (HU-INMO-12, 14, 23, 35, 33, 18, 19)
    grupos_de_acciones: ClassVar[dict[str, str]] = {
        "inmo_resolver_ubicacion": "ubicacion",
        "inmo_buscar": "busqueda",
        "inmo_registrar_feedback": "busqueda",
        "inmo_perfil_actual": "busqueda",
        "inmo_ver_ficha": "busqueda",
        "inmo_comparar": "busqueda",
        "inmo_activar_alertas": "busqueda",
        "inmo_entorno": "entorno",
        "inmo_desplazamiento": "entorno",
        "inmo_guardar_destino": "entorno",
        "inmo_link_canon": "arriendo",
        "inmo_precio_sugerido": "precio_sugerido",
        "inmo_iniciar_captacion": "captacion",
        "inmo_actualizar_captacion": "captacion",
        "inmo_enviar_captacion": "captacion",
        "inmo_disponibilidad_visita": "visitas",
        "inmo_agendar_visita": "visitas",
        "inmo_reprogramar_visita": "visitas",
        "inmo_cancelar_visita": "visitas",
        "inmo_registrar_encuesta": "visitas",
    }
    declared_avisos: ClassVar[list[AvisoDeclarado]] = AVISOS  # HU-INMO-24: mora al propietario y aviso del incremento (ADR-0157)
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
        {"label": "KPIs", "path": "/inmobiliario/kpis", "section_key": "pack_inmobiliario:kpis"},
        {"label": "Mercado", "path": "/inmobiliario/mercado", "section_key": "pack_inmobiliario:mercado"},
    ]
    section_keys: ClassVar[list[str]] = [
        "pack_inmobiliario:inventario",
        "pack_inmobiliario:captaciones",
        "pack_inmobiliario:oportunidades",
        "pack_inmobiliario:contratos",
        "pack_inmobiliario:kpis",
        "pack_inmobiliario:mercado",
    ]

    def public_routes(self) -> list[Any]:
        """Formulario público de captación (HU-INMO-18): `POST /api/pack/pack_inmobiliario/captaciones/{slug}`."""
        from pack_inmobiliario.formulario_captacion import router

        return [router]

    def admin_api_routes(self) -> list[Any]:
        """API admin del panel: inventario, importación, asesores y captaciones (HU-INMO-11), oportunidades (HU-INMO-20), contratos (HU-INMO-23) el precio sugerido (HU-INMO-33) los KPIs (HU-INMO-26) y el mercado (HU-INMO-41)."""
        from pack_inmobiliario.admin_api import router
        from pack_inmobiliario.cma_api import router as cma
        from pack_inmobiliario.contratos_api import router as contratos
        from pack_inmobiliario.kpis_api import router as kpis
        from pack_inmobiliario.mercado_api import router as mercado
        from pack_inmobiliario.oportunidades_api import router as oportunidades

        return [router, oportunidades, contratos, cma, kpis, mercado]

    def formas_de_datos_de_prueba(self) -> list[FormaDeDatos]:
        """Inmuebles de ejemplo para probar el agente (HU-QA-10, ADR-0146)."""
        from pack_inmobiliario.datos_de_prueba import formas

        return formas()

    async def sembrar_datos_de_prueba(
        self, tenant_id: uuid.UUID, modo: str, datos: BaseModel, contexto: ContextoDeNegocio
    ) -> list[RegistroSembrado]:
        from pack_inmobiliario.datos_de_prueba import sembrar

        return await sembrar(tenant_id, modo, datos, contexto)

    async def retirar_datos_de_prueba(self, tenant_id: uuid.UUID, registros: list[RegistroSembrado]) -> int:
        from pack_inmobiliario.datos_de_prueba import retirar

        return await retirar(tenant_id, registros)

    async def describir_registros(self, tenant_id: uuid.UUID, registros: list[RegistroSembrado]) -> list[Any]:
        """Los inmuebles de prueba en palabras, para «Lo cargado» (HU-QA-16)."""
        from pack_inmobiliario.datos_de_prueba import describir

        return await describir(tenant_id, registros)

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
        # HU-INMO-18: el propietario capta su inmueble por conversación (borrador, autorización de datos y envío al asesor).
        host.register_skill(CaptacionSkill())
        # HU-INMO-19: visitas con el asesor del inmueble, sobre la agenda del core (ADR-0159).
        host.register_skill(VisitasSkill())
        # HU-INMO-17: los montos de la ficha los verifica el core (claves `precio`/`monto`); aquí solo se declaran los cierres.
        from pack_inmobiliario.afirmaciones import afirmaciones

        host.register_afirmaciones(afirmaciones)
        # HU-INMO-07: el relevo al asesor del caso. Suscripción con tracking (`host.subscribe`): se limpia al desactivar.
        from core.shared.events import ON_ESCALATION_TRIGGERED
        from pack_inmobiliario.relevo import al_escalar

        host.subscribe(ON_ESCALATION_TRIGGERED, al_escalar)
        # HU-INMO-19: si el asesor reprograma o cancela en la Agenda una cita de visita, la visita lo sigue (ADR-0159 §4).
        from core.shared.events import ON_APPOINTMENT_CHANGED
        from pack_inmobiliario.visitas import al_cambiar_cita

        host.subscribe(ON_APPOINTMENT_CHANGED, al_cambiar_cita)
        # HU-INMO-21: la Agenda marca la asistencia; la visita pasa a realizada / no asistió y de ahí sale la encuesta.
        from core.shared.events import ON_APPOINTMENT_ATTENDED, ON_APPOINTMENT_NO_SHOW
        from pack_inmobiliario import seguimiento

        host.subscribe(ON_APPOINTMENT_ATTENDED, seguimiento.al_asistir)
        host.subscribe(ON_APPOINTMENT_NO_SHOW, seguimiento.al_no_asistir)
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
