"""Configuración de pack-inmobiliario (Pydantic → formulario automático en el panel).

HU-INMO-10 trae la parte que usa el inventario: país, moneda, ciudad, el vocabulario de tipos y características, y la
privacidad de la dirección. Los pesos de scoring, la geocodificación, las visitas y los arriendos se suman en sus HU
(design.md «Configuración»); este esquema solo crece añadiendo campos con valor por defecto.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator

from core.mcp.types import BasePluginConfig

TIPOS_INMUEBLE = ["apartamento", "casa", "local", "oficina", "bodega", "lote", "finca"]
CARACTERISTICAS = [
    "ascensor",
    "balcon",
    "gimnasio",
    "mascotas",
    "piscina",
    "porteria_24h",
    "terraza",
    "zona_bbq",
    "amoblado",
    "vista_ciudad",
]


class InmobiliarioConfig(BasePluginConfig):
    pais: str = Field(default="CO", description="País de operación (ISO-3166)")
    moneda: str = Field(default="COP", description="Moneda ISO-4217 de los precios y cánones")
    ciudad_por_defecto: str = Field(default="", description="Ciudad que se asume cuando el inmueble no la trae")
    tipos_inmueble: list[str] = Field(
        default_factory=lambda: list(TIPOS_INMUEBLE),
        description="Tipos de inmueble que maneja el negocio (el tipo de cada inmueble se valida contra esta lista)",
    )
    caracteristicas: list[str] = Field(
        default_factory=lambda: list(CARACTERISTICAS),
        description="Vocabulario de características (comodidades) que se pueden marcar en un inmueble",
    )
    revelar_direccion: Literal["nunca", "tras_agendar", "siempre"] = Field(
        default="tras_agendar",
        description="Cuándo se le muestra al cliente la dirección exacta (antes solo ve el barrio y distancias redondeadas)",
    )
    radio_cercania_max_m: int = Field(
        default=2000,
        ge=100,
        le=10_000,
        description="Distancia máxima a la que se busca el punto de interés más cercano de cada categoría",
    )
    radio_conteo_m: int = Field(
        default=500,
        ge=100,
        le=5_000,
        description="Radio en el que se cuentan los puntos de interés de cada categoría alrededor de un inmueble",
    )
    texto_lista_lugares: str = Field(
        default="¿A cuál de estos lugares te refieres?",
        max_length=200,
        description="Texto que acompaña la lista de lugares que el cliente debe confirmar",
    )
    boton_lista_lugares: str = Field(
        default="Elegir lugar", max_length=20, description="Texto del botón que abre la lista de lugares"
    )
    # HU-INMO-35 (ADR-0162, ADR-0017): entorno del barrio y tiempo de desplazamiento. El ruteo es de la plataforma
    # (`core.routing`, ADR-0163), no del negocio: aquí solo van el tope de destinos y los textos del bloque.
    max_destinos_por_conversacion: int = Field(
        default=3,
        ge=1,
        le=5,
        description="Cuántos destinos (trabajo, colegio…) puede confirmar un cliente en una conversación para pedir tiempos",
    )
    texto_sin_trafico: str = Field(
        default="Tiempos estimados, sin tráfico en tiempo real.",
        max_length=200,
        description="Aviso que acompaña siempre los tiempos de desplazamiento",
    )
    texto_ruteo_no_disponible: str = Field(
        default="Por ahora no puedo calcular tiempos de desplazamiento. Si quieres, te cuento qué hay cerca del inmueble.",
        max_length=300,
        description="Lo que se responde cuando el servicio de rutas no está disponible o no calcula ese modo",
    )
    texto_transporte_publico: str = Field(
        default="No calculo tiempos en transporte público; esta es la estación de transporte masivo más cercana a cada inmueble:",
        max_length=300,
        description="Encabezado cuando el cliente pregunta por transporte público (solo se da la distancia a la estación más cercana)",
    )
    texto_seguridad: str = Field(
        default=(
            "No puedo darte un puntaje ni una opinión sobre la seguridad de un barrio. "
            "Si quieres, te comunico con un asesor que conoce la zona."
        ),
        max_length=400,
        description="Respuesta fija a las preguntas sobre seguridad, ruido o calidad del aire (no se califican zonas)",
    )
    texto_entorno_sin_datos: str = Field(
        default="Todavía no tengo información de lo que hay alrededor de este inmueble.",
        max_length=300,
        description="Lo que se responde cuando el inmueble aún no tiene cercanías calculadas",
    )
    texto_poi_sin_nombre: str = Field(
        default="sin nombre",
        max_length=40,
        description="Cómo se nombra un punto de interés que OpenStreetMap trae sin nombre",
    )
    radio_urbano_m: int = Field(
        default=500,
        ge=100,
        le=10_000,
        description="Radio de «cerca de» sin cifra cuando el lugar es urbano (la búsqueda por radio, HU-INMO-14)",
    )
    radio_suburbano_m: int = Field(
        default=1_000,
        ge=100,
        le=10_000,
        description="Radio de «cerca de» sin cifra cuando el lugar es suburbano o rural",
    )
    radio_max_m: int = Field(
        default=10_000, ge=500, le=50_000, description="Radio máximo que acepta la búsqueda; lo que pida el cliente se recorta aquí"
    )
    tolerancia_presupuesto_pct: int = Field(
        default=10,
        ge=0,
        le=30,
        description="Cuánto por encima del presupuesto máximo todavía se muestra un inmueble (filtro duro, design.md)",
    )
    max_resultados: int = Field(default=5, ge=1, le=10, description="Inmuebles que se muestran por búsqueda")
    texto_lista_inmuebles: str = Field(
        default="Estas son las opciones que encontré:",
        max_length=200,
        description="Texto que acompaña la lista de inmuebles encontrados",
    )
    boton_lista_inmuebles: str = Field(default="Ver opciones", max_length=20, description="Texto del botón que abre la lista de inmuebles")
    max_busquedas_por_conversacion_dia: int = Field(
        default=30,
        ge=1,
        le=500,
        description="Búsquedas que una conversación puede hacer al día (frena reconstruir una dirección reservada moviendo el radio)",
    )

    # HU-INMO-24 (ADR-0156 §8): mora e incremento anual del canon. Quién carga el IPC y quién aprueba se decide en P-28:
    # mientras tanto lo carga el negocio aquí y lo aprueba un asesor desde el panel.
    notificar_propietario_mora: bool = Field(
        default=False,
        description="Avisar también al propietario del inmueble cuando el canon de su arriendo entra en mora",
    )
    incremento_requiere_aprobacion: bool = Field(
        default=True,
        description="Si es verdadero, un asesor debe aprobar cada incremento propuesto antes de avisar al arrendatario",
    )
    aviso_incremento_dias: int = Field(
        default=30,
        ge=5,  # pack-subscriptions genera el cargo unos días antes del cobro: el valor nuevo debe quedar programado antes
        le=180,
        description="Días de anticipación con que se propone el incremento y con que debe avisarse por escrito al arrendatario",
    )
    ipc_por_anio: dict[str, float] = Field(
        default_factory=dict,
        description=(
            "IPC anual de Colombia en porcentaje, por año calendario (por ejemplo {\"2025\": 5.2}). "
            "El incremento de un contrato de vivienda usa el IPC del año calendario anterior a su fecha efectiva (Ley 820 de 2003, art. 20)"
        ),
    )
    @field_validator("ipc_por_anio")
    @classmethod
    def _ipc_en_rango(cls, valor: dict[str, float]) -> dict[str, float]:
        """Un error de tecleo (52 por 5.2) volvería «legal» un aumento del 52 %: el IPC anual se acota."""
        for anio, pct in valor.items():
            if not (anio.isdigit() and len(anio) == 4 and 2000 <= int(anio) <= 2100):
                raise ValueError(f"«{anio}» no es un año válido")
            if not 0 <= pct <= 30:
                raise ValueError(f"El IPC de {anio} debe estar entre 0 y 30 %")
        return valor

    texto_mora_propietario: str = Field(
        default="El canon del inmueble {inmueble.codigo} sigue sin pagarse (desde {mora.desde}). Tu asesor ya está al tanto.",
        max_length=400,
        description="Aviso al propietario cuando el canon de su inmueble entra en mora",
        json_schema_extra={"mensaje": "whatsapp", "format": "textarea"},
    )
    texto_ajuste_canon: str = Field(
        default=(
            "Te informamos que el canon del inmueble {inmueble.codigo} pasará de {ajuste.canon_anterior} "
            "a {ajuste.canon_nuevo} desde el {ajuste.fecha_efectiva}, según lo pactado en tu contrato."
        ),
        max_length=500,
        description="Aviso escrito al arrendatario del incremento anual del canon",
        json_schema_extra={"mensaje": "whatsapp", "format": "textarea"},
    )


async def config_del_negocio() -> InmobiliarioConfig:
    """La configuración del pack para el negocio actual (la de `tenant_scope`), o la de fábrica si aún no tiene fila."""
    from core.plugin_manager import plugin_manager

    cargada = await plugin_manager.load_config("pack_inmobiliario")
    return cargada if isinstance(cargada, InmobiliarioConfig) else InmobiliarioConfig()
