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

    # --- Precio sugerido por comparables (HU-INMO-33, ADR-0162). Los coeficientes son iniciales y se calibran con los cierres del piloto.
    cma_min_comparables: int = Field(
        default=3,
        ge=3,
        le=20,
        description="Comparables mínimos para mostrar un rango (nunca menos de 3: con uno solo se deduciría el precio de otro propietario); con menos, «sin datos suficientes»",
    )
    cma_puntaje_min: int = Field(default=50, ge=0, le=100, description="Puntaje mínimo (de 100) para que un inmueble cuente como comparable")
    cma_radio_max_m: int = Field(default=2000, ge=100, le=20_000, description="Distancia máxima a la que se buscan comparables del inmueble")
    cma_meses_cierre: int = Field(default=18, ge=1, le=60, description="Antigüedad máxima de un cierre real (precio de cierre) para usarlo como comparable")
    cma_max_comparables: int = Field(default=20, ge=3, le=50, description="Comparables que se conservan por cálculo (los de mayor puntaje)")
    cma_pesos: dict[str, int] = Field(
        default_factory=lambda: {
            "ubicacion": 25,
            "estrato": 15,
            "area": 15,
            "tipo": 10,
            "habitaciones_banos": 10,
            "antiguedad": 10,
            "parqueaderos": 5,
            "frescura": 10,
        },
        description="Puntos de cada factor del puntaje de similitud; el puntaje se normaliza a 100 con su suma",
    )
    cma_tipos_alternativos: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "apartamento": ["casa"],
            "casa": ["apartamento"],
            "local": ["oficina"],
            "oficina": ["local"],
        },
        description="Tipos que cuentan como comparables de un tipo cuando no hay del mismo (puntúan la mitad)",
    )
    cma_ajuste_area_pct_por_pct: float = Field(default=0.3, ge=0, le=2, description="% de ajuste del precio por m² por cada 1 % de diferencia de área")
    cma_tope_area_pct: float = Field(default=10, ge=0, le=50, description="Tope (±%) del ajuste por área")
    cma_ajuste_antiguedad_pct_por_anio: float = Field(default=0.5, ge=0, le=5, description="% de ajuste por cada año de diferencia de antigüedad")
    cma_tope_antiguedad_pct: float = Field(default=15, ge=0, le=50, description="Tope (±%) del ajuste por antigüedad")
    cma_ajuste_estrato_pct_por_nivel: float = Field(default=3, ge=0, le=20, description="% de ajuste por cada nivel de estrato de diferencia (por calibrar con el piloto)")
    cma_tope_estrato_pct: float = Field(default=10, ge=0, le=50, description="Tope (±%) del ajuste por estrato")
    cma_ajuste_parqueadero_pct: float = Field(default=3, ge=0, le=20, description="% de ajuste por cada parqueadero de diferencia")
    cma_ajuste_caracteristicas_pct: dict[str, float] = Field(
        default_factory=dict,
        description="% de ajuste por cada característica valorada (del vocabulario del negocio) que difiere entre el inmueble y el comparable",
    )
    cma_tope_otros_pct: float = Field(default=10, ge=0, le=50, description="Tope (±%) de los ajustes por parqueadero y por características")
    cma_descuento_negociacion_pct: float = Field(default=5, ge=0, le=30, description="Descuento que se aplica al precio de un comparable publicado (no cerrado) por el margen de negociación")
    cma_tope_total_pct: float = Field(default=30, ge=0, le=60, description="Tope (±%) de la suma de ajustes de un comparable")
    cma_frescura_dias_cierre: int = Field(default=180, ge=1, description="Un cierre de hasta estos días puntúa la frescura completa")
    cma_frescura_dias_publicado: int = Field(default=90, ge=1, description="Un comparable publicado hace hasta estos días puntúa la frescura completa")
    cma_confianza_alta_n: int = Field(default=8, ge=1, description="Comparables mínimos de la confianza alta")
    cma_confianza_alta_dispersion: float = Field(default=0.15, gt=0, description="Dispersión (coeficiente de variación) máxima de la confianza alta")
    cma_confianza_media_n: int = Field(default=5, ge=1, description="Comparables mínimos de la confianza media")
    cma_confianza_media_dispersion: float = Field(default=0.25, gt=0, description="Dispersión (coeficiente de variación) máxima de la confianza media")
    cma_redondeo_arriendo: int = Field(default=10_000, ge=1, description="El rango de un canon se redondea a este múltiplo en pesos")
    cma_redondeo_venta: int = Field(default=1_000_000, ge=1, description="El rango de un precio de venta se redondea a este múltiplo en pesos")
    mostrar_precio_sugerido_al_propietario: bool = Field(
        default=False,
        description="Si es true, al terminar la captación por chat el propietario recibe el rango, el número de comparables y la confianza",
    )
    texto_cma_aviso: str = Field(
        default="Es una estimación orientativa con inmuebles parecidos del negocio; no es un avalúo.",
        min_length=10,  # obligatorio (ADR-0162 §1): no se puede dejar vacío
        max_length=300,
        description="Aviso que acompaña siempre el precio sugerido",
    )
    texto_cma_sin_datos: str = Field(
        default="Todavía no hay inmuebles parecidos suficientes para sugerir un precio; un asesor lo revisará contigo.",
        max_length=300,
        description="Lo que se le dice al propietario cuando no hay comparables suficientes",
    )
    texto_cma_rango: str = Field(
        default="Rango sugerido ({operacion}): entre {bajo} y {alto}, con un valor central de {medio}. Comparables: {n}. Confianza: {confianza}.",
        max_length=300,
        description="Línea del precio sugerido; usa {operacion}, {bajo}, {medio}, {alto}, {n} y {confianza}",
        json_schema_extra={"mensaje": "whatsapp"},
    )
    texto_cma_sin_datos_asesor: str = Field(
        default="Sin datos suficientes para sugerir un precio: amplía el radio de búsqueda o fija el precio tú mismo.",
        max_length=300,
        description="Lo que ve el asesor cuando no hay comparables suficientes",
    )

    @field_validator("cma_pesos")
    @classmethod
    def _factores_conocidos(cls, pesos: dict[str, int]) -> dict[str, int]:
        """Un factor mal escrito sumaría peso sin aportar puntos y bajaría el máximo por debajo de 100 sin avisar."""
        conocidos = {"ubicacion", "estrato", "area", "tipo", "habitaciones_banos", "antiguedad", "parqueaderos", "frescura"}
        desconocidos = set(pesos) - conocidos
        if desconocidos:
            raise ValueError(f"Factores desconocidos en cma_pesos: {sorted(desconocidos)}")
        return pesos
