"""Configuración de pack-inmobiliario (Pydantic → formulario automático en el panel).

HU-INMO-10 trae la parte que usa el inventario: país, moneda, ciudad, el vocabulario de tipos y características, y la
privacidad de la dirección. Los pesos de scoring, la geocodificación, las visitas y los arriendos se suman en sus HU
(design.md «Configuración»); este esquema solo crece añadiendo campos con valor por defecto.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from core.mcp.types import BasePluginConfig

TIPOS_INMUEBLE = ["apartamento", "apartaestudio", "casa", "local", "oficina", "bodega", "lote", "finca"]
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

    # --- Recomendación: puntaje, explicación y relajación de filtros (HU-INMO-15, design.md «Recomendación») ---
    peso_precio: float = Field(default=0.30, ge=0, le=1, description="Peso del precio en el puntaje de una recomendación")
    peso_ubicacion: float = Field(default=0.25, ge=0, le=1, description="Peso de la ubicación (zona o radio) en el puntaje")
    peso_tamano: float = Field(default=0.15, ge=0, le=1, description="Peso del tamaño y las habitaciones en el puntaje")
    peso_deseables: float = Field(default=0.10, ge=0, le=1, description="Peso de las características deseables en el puntaje")
    peso_cercanias: float = Field(default=0.10, ge=0, le=1, description="Peso de las cercanías pedidas en el puntaje")
    peso_calidad: float = Field(default=0.05, ge=0, le=1, description="Peso de la calidad del aviso (fotos, descripción, reciente)")
    candidatos_max: int = Field(
        default=200, ge=10, le=500, description="Candidatos que se puntúan por búsqueda (los filtros duros ya los acotaron)"
    )
    fotos_calidad: int = Field(default=5, ge=1, le=30, description="Fotos que hacen completo un aviso (factor calidad)")
    dias_aviso_reciente: int = Field(default=30, ge=1, le=365, description="Días desde la publicación en que un aviso se considera reciente")
    min_sin_relajar: int = Field(
        default=3, ge=1, le=10, description="Resultados desde los que una relajación se considera suficiente: la escalera se detiene ahí"
    )
    orden_relajacion: list[Literal["presupuesto", "radio", "habitaciones", "cercanias", "tipo"]] = Field(
        default_factory=lambda: ["presupuesto", "radio", "habitaciones", "cercanias", "tipo"],
        description="Escalera de relajación cuando no hay resultados (se intenta en este orden; quitar un paso lo apaga)",
    )
    relajar_presupuesto_pct: int = Field(default=10, ge=1, le=50, description="Cuánto se sube el presupuesto máximo al relajarlo")
    relajar_radio_factor: float = Field(default=1.5, ge=1.1, le=3, description="Cuánto se multiplica el radio al relajarlo")
    tipos_alternativos: dict[str, list[str]] = Field(
        default_factory=lambda: {"apartamento": ["apartaestudio"], "apartaestudio": ["apartamento"]},
        description="Tipos de inmueble que sirven de alternativa cuando el pedido no tiene resultados (tipo → tipos)",
    )
    texto_razon_precio_dentro: str = Field(default="{valor}, dentro de tu presupuesto", max_length=120, description="Razón: precio dentro del presupuesto", json_schema_extra={"mensaje": "whatsapp"})
    texto_razon_precio_sobre: str = Field(default="{valor}, un poco sobre tu presupuesto", max_length=120, description="Razón: precio en la tolerancia", json_schema_extra={"mensaje": "whatsapp"})
    texto_razon_precio: str = Field(default="{valor}", max_length=120, description="Razón: precio cuando el cliente no dio presupuesto", json_schema_extra={"mensaje": "whatsapp"})
    texto_razon_ubicacion_cerca: str = Field(default="a unos {valor} m de {lugar}", max_length=120, description="Razón: distancia al lugar", json_schema_extra={"mensaje": "whatsapp"})
    texto_razon_ubicacion_zona: str = Field(default="en {valor}", max_length=120, description="Razón: está en la zona pedida", json_schema_extra={"mensaje": "whatsapp"})
    texto_razon_tamano: str = Field(default="{valor}", max_length=120, description="Razón: habitaciones y área", json_schema_extra={"mensaje": "whatsapp"})
    texto_razon_deseable: str = Field(default="tiene {valor}", max_length=120, description="Razón: característica deseable", json_schema_extra={"mensaje": "whatsapp"})
    texto_razon_cercania: str = Field(default="{categoria} a unos {valor} m", max_length=120, description="Razón: cercanía pedida", json_schema_extra={"mensaje": "whatsapp"})
    texto_razon_calidad: str = Field(default="aviso completo, con {valor} fotos", max_length=120, description="Razón: calidad del aviso", json_schema_extra={"mensaje": "whatsapp"})
    texto_razon_tipo: str = Field(default="{valor}", max_length=120, description="Razón de relleno: tipo y barrio", json_schema_extra={"mensaje": "whatsapp"})
    rotulo_rel_presupuesto: str = Field(default="Hasta {valor}", max_length=24, description="Título de la opción «subir el presupuesto»", json_schema_extra={"mensaje": "whatsapp"})
    rotulo_rel_radio: str = Field(default="Ampliar a {valor}", max_length=24, description="Título de la opción «ampliar la zona o el radio»", json_schema_extra={"mensaje": "whatsapp"})
    rotulo_rel_habitaciones: str = Field(default="{valor} hab o más", max_length=24, description="Título de la opción «una habitación menos»", json_schema_extra={"mensaje": "whatsapp"})
    rotulo_rel_cercanias: str = Field(default="Sin cercanías", max_length=24, description="Título de la opción «quitar las cercanías pedidas»")
    rotulo_rel_tipo: str = Field(default="Incluir {valor}", max_length=24, description="Título de la opción «tipo alternativo»", json_schema_extra={"mensaje": "whatsapp"})
    texto_lista_relajaciones: str = Field(
        default="No encontré con todo lo que pides. Con estos ajustes sí hay opciones:",
        max_length=200,
        description="Texto que acompaña la lista de ajustes cuando no hay resultados",
    )
    boton_lista_relajaciones: str = Field(default="Ver ajustes", max_length=20, description="Texto del botón que abre la lista de ajustes")
