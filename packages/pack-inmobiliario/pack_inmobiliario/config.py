"""Configuración de pack-inmobiliario (Pydantic → formulario automático en el panel).

HU-INMO-10 trae la parte que usa el inventario: país, moneda, ciudad, el vocabulario de tipos y características, y la
privacidad de la dirección. Los pesos de scoring, la geocodificación, las visitas y los arriendos se suman en sus HU
(design.md «Configuración»); este esquema solo crece añadiendo campos con valor por defecto.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator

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
    texto_ficha_direccion_reservada: str = Field(
        default="La dirección exacta te la damos cuando agendes la visita; las distancias son aproximadas.",
        max_length=200,
        description="Aviso al final de la ficha mientras la dirección exacta está reservada (ver «Cuándo se revela la dirección»)",
    )
    # HU-INMO-36 (ADR-0162): textos de las diferencias de la comparación. Las cifras las calcula el servidor.
    texto_comparar_diferencias: str = Field(
        default="Diferencias:",
        max_length=60,
        description="Encabezado de las diferencias al comparar inmuebles",
        json_schema_extra={"mensaje": "whatsapp"},
    )
    texto_comparar_dif_precio: str = Field(
        default="La {n} cuesta {valor} menos que la {otra}.",
        max_length=160,
        description="Diferencia de precio o canon al comparar (variables: n, otra, valor)",
        json_schema_extra={"mensaje": "whatsapp"},
    )
    texto_comparar_dif_minutos: str = Field(
        default="La {n} está {valor} min más cerca de {destino} que la {otra}.",
        max_length=160,
        description="Diferencia de tiempo al destino al comparar (variables: n, otra, valor, destino)",
        json_schema_extra={"mensaje": "whatsapp"},
    )
    texto_comparar_dif_area: str = Field(
        default="La {n} tiene {valor} m² más de área que la {otra}.",
        max_length=160,
        description="Diferencia de área al comparar (variables: n, otra, valor)",
        json_schema_extra={"mensaje": "whatsapp"},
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

    # HU-INMO-18: captación de propietarios (por chat y por formulario).
    fotos_minimas: int = Field(default=3, ge=0, le=20, description="Fotos que debe traer una captación para poder enviarse")
    fotos_maximas: int = Field(default=12, ge=1, le=30, description="Fotos máximas por captación (las que sobran se ignoran)")
    distancia_duplicado_m: int = Field(
        default=30,
        ge=0,
        le=500,
        description="Un inmueble publicado del mismo tipo a esta distancia o menos marca la captación como posible duplicado",
    )
    formulario_activo: bool = Field(
        default=False, description="Recibir captaciones desde el formulario público del negocio (exige Turnstile configurado)"
    )
    formulario_origenes: list[str] = Field(
        default_factory=list,
        description="Dominios de las páginas donde está el formulario (solo se aceptan envíos validados desde ellos)",
    )
    texto_captacion_aviso_datos: str = Field(
        default="Antes de enviar tu inmueble necesito tu autorización para tratar tus datos. Lee el aviso y responde «acepto» o «no».",
        max_length=300,
        description="Mensaje que acompaña el aviso de datos cuando el propietario aún no lo ha aceptado",
        json_schema_extra={"mensaje": "whatsapp", "format": "textarea"},
    )

    # --- Perfil de búsqueda persistente y preferencias implícitas (HU-INMO-16) ---
    peso_implicitas: float = Field(
        default=0.05, ge=0, le=1, description="Peso de las preferencias implícitas (aprendidas del feedback) en el puntaje"
    )
    implicitas_umbral: int = Field(
        default=2, ge=1, le=10, description="«No me interesa» por el mismo motivo desde los que el servidor aprende una preferencia"
    )
    implicitas_paso: float = Field(default=0.2, gt=0, le=1, description="Cuánto pesa cada «no me interesa» por el mismo motivo")
    implicitas_tope: float = Field(default=0.6, gt=0, le=1, description="Tope del peso de cada preferencia implícita")
    sinonimos_atributos: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "parqueadero": ["parqueadero", "parqueaderos", "garaje", "garage", "cochera"],
            "mascotas": ["mascota", "mascotas", "perro", "perros", "gato", "gatos"],
            "ascensor": ["ascensor", "elevador"],
            "balcon": ["balcon", "balcón"],
            "terraza": ["terraza"],
            "piscina": ["piscina"],
            "gimnasio": ["gimnasio", "gym"],
        },
        description=(
            "Palabras con las que el cliente nombra un atributo del inmueble al decir por qué no le interesó (atributo → palabras). "
            "`parqueadero` se mide por el número de parqueaderos; los demás, por las características del inmueble"
        ),
    )
    perfil_inactivo_meses: int = Field(
        default=12, ge=1, le=60, description="Meses sin buscar tras los que el perfil de búsqueda de un cliente se cierra"
    )
    texto_confirmar_perfil: str = Field(
        default="Retomo tu búsqueda: {resumen}. ¿Busco con eso?",
        max_length=200,
        description="Línea con la que se confirma el perfil guardado antes de buscar con él; usa {resumen}",
        json_schema_extra={"mensaje": "whatsapp"},
    )
    # HU-INMO-19 (ADR-0159): visitas con el asesor del inmueble. La cita se reserva en la agenda del asesor por la capacidad del
    # core; aquí solo la duración, la ventana que se ofrece y los textos que el servidor manda al cliente.
    duracion_visita_min: int = Field(
        default=45, ge=15, le=240, description="Minutos que dura una visita a un inmueble (lo que se reserva en la agenda del asesor)"
    )
    dias_ventana_visitas: int = Field(
        default=14, ge=1, le=31, description="Cuántos días hacia adelante se ofrecen horarios de visita"
    )
    max_horarios_visita: int = Field(
        default=8, ge=1, le=10, description="Horarios que se le ofrecen al cliente en la lista (WhatsApp admite hasta 10 filas)"
    )
    texto_lista_horarios: str = Field(
        default="Estos son los horarios disponibles para visitarlo:",
        max_length=200,
        description="Texto que acompaña la lista de horarios de visita",
        json_schema_extra={"mensaje": "whatsapp"},
    )
    boton_lista_horarios: str = Field(default="Ver horarios", max_length=20, description="Texto del botón que abre la lista de horarios")
    texto_preguntar_visita: str = Field(
        default="Visita a {inmueble}: {fecha} a las {hora}. ¿Confirmas?",
        max_length=300,
        description="Pregunta antes de agendar una visita; usa {inmueble}, {fecha} y {hora}",
        json_schema_extra={"mensaje": "whatsapp"},
    )
    texto_preguntar_cambio_visita: str = Field(
        default="Tu visita a {inmueble} pasaría al {fecha} a las {hora}. ¿Confirmas el cambio?",
        max_length=300,
        description="Pregunta antes de mover una visita; usa {inmueble}, {fecha} y {hora}",
        json_schema_extra={"mensaje": "whatsapp"},
    )
    texto_visita_confirmada: str = Field(
        default="¡Listo! Tu visita a {inmueble} quedó para el {fecha} a las {hora}. Te espera en {direccion}. Te recordaremos antes de la visita.",
        max_length=400,
        description="Confirmación de la visita con la dirección exacta; usa {inmueble}, {fecha}, {hora} y {direccion}",
        json_schema_extra={"mensaje": "whatsapp", "format": "textarea"},
    )
    texto_visita_confirmada_sin_direccion: str = Field(
        default="¡Listo! Tu visita a {inmueble} quedó para el {fecha} a las {hora}. Te enviaremos la dirección antes de la visita.",
        max_length=400,
        description="Confirmación cuando el negocio no entrega la dirección por el chat; usa {inmueble}, {fecha} y {hora}",
        json_schema_extra={"mensaje": "whatsapp", "format": "textarea"},
    )
    texto_visita_reprogramada: str = Field(
        default="Listo, moví tu visita a {inmueble} para el {fecha} a las {hora}.",
        max_length=300,
        description="Confirmación de una visita reprogramada; usa {inmueble}, {fecha} y {hora}",
        json_schema_extra={"mensaje": "whatsapp"},
    )
    texto_visita_cancelada: str = Field(
        default="Listo, cancelé tu visita a {inmueble} del {fecha} a las {hora}.",
        max_length=300,
        description="Confirmación de una visita cancelada; usa {inmueble}, {fecha} y {hora}",
        json_schema_extra={"mensaje": "whatsapp"},
    )

    # HU-INMO-21: seguimiento tras la visita. Las horas de espera son del negocio; los textos llevan {variables}.
    horas_encuesta_post_visita: int = Field(
        default=2, ge=1, le=72, description="Horas después de marcar la visita como realizada para mandar la encuesta al cliente"
    )
    texto_encuesta_post_visita: str = Field(
        default=(
            "Hola {cliente.nombre}, ¿cómo te fue en la visita a {inmueble.titulo}? Califícala de 1 (muy mala) a 5 "
            "(excelente) y cuéntame si el inmueble te interesa."
        ),
        max_length=500,
        description="Encuesta al cliente tras la visita (variables: cliente.nombre, inmueble.titulo)",
        json_schema_extra={"mensaje": "whatsapp", "format": "textarea"},
    )
    texto_encuesta_gracias: str = Field(
        default="¡Gracias por tu opinión sobre {inmueble}!",
        max_length=300,
        description="Cierre cuando el cliente responde la encuesta (variable: inmueble)",
        json_schema_extra={"mensaje": "whatsapp"},
    )
    texto_encuesta_gracias_interes: str = Field(
        default="¡Gracias por tu opinión sobre {inmueble}! Ya le avisé a tu asesor que te interesa para que siga contigo.",
        max_length=300,
        description="Cierre cuando el cliente dice que el inmueble le interesa (variable: inmueble)",
        json_schema_extra={"mensaje": "whatsapp"},
    )

    # HU-INMO-22: alertas de coincidencias y reenganche de leads. Son avisos de MARKETING: el core exige consentimiento
    # `promociones` vigente, plan con campañas, el tope semanal de aquí y una plantilla MARKETING aprobada (HU-CHAN-03). El pack
    # no guarda consentimiento propio; solo declara los avisos y decide a quién y cuándo emitirlos.
    alertas_max_por_semana: int = Field(
        default=2,
        ge=1,
        le=7,
        description="Máximo de mensajes de marketing por cliente en 7 días (alertas de coincidencias y reenganche comparten el cupo)",
    )
    dias_reenganche: int = Field(
        default=14, ge=7, le=180, description="Días sin actividad de una oportunidad abierta para intentar recuperar al lead"
    )
    texto_alerta_coincidencia: str = Field(
        default=(
            "Hola {cliente.nombre}, salió un inmueble que encaja con lo que buscas: {inmueble.titulo} en {inmueble.barrio}, "
            "por {inmueble.precio}. Escríbeme si quieres verlo o agendar una visita. Responde BAJA para dejar de recibir avisos."
        ),
        max_length=500,
        description="Alerta al cliente cuando se publica un inmueble que cumple su búsqueda (variables: cliente.nombre, inmueble.titulo, inmueble.barrio, inmueble.precio)",
        json_schema_extra={"mensaje": "whatsapp", "format": "textarea"},
    )
    texto_reenganche: str = Field(
        default=(
            "Hola {cliente.nombre}, ¿sigues buscando inmueble? Cuéntame si cambió algo de lo que necesitas y retomamos donde "
            "quedamos. Responde BAJA para dejar de recibir mensajes."
        ),
        max_length=400,
        description="Mensaje para retomar a un cliente que se enfrió (variable: cliente.nombre)",
        json_schema_extra={"mensaje": "whatsapp", "format": "textarea"},
    )
    umbral_baja_precio_pct: float = Field(
        default=5.0, gt=0, le=90, description="Baja neta de precio (en %) desde la cual se avisa a quienes mostraron interés en el inmueble"
    )
    espera_baja_precio_min: int = Field(
        default=60,
        ge=0,
        le=1440,
        description="Minutos que debe reposar un cambio de precio antes de avisarlo (una corrección dentro de ese lapso no avisa)",
    )
    texto_precio_bajo: str = Field(
        default=(
            "Hola {cliente.nombre}, bajó de precio un inmueble que te interesó: {inmueble.titulo} en {inmueble.barrio}, "
            "de {inmueble.precio_anterior} a {inmueble.precio}. Escríbeme si quieres retomarlo o agendar una visita. "
            "Responde BAJA para dejar de recibir avisos."
        ),
        max_length=500,
        description=(
            "Aviso de baja de precio (marketing; plantilla de Meta `precio_bajo_para_ti`). Variables: cliente.nombre, inmueble.titulo, "
            "inmueble.barrio, inmueble.precio_anterior, inmueble.precio"
        ),
        json_schema_extra={"mensaje": "whatsapp", "format": "textarea"},
    )
    texto_alertas_activadas: str = Field(
        default="Listo, te aviso por aquí cuando salga un inmueble que encaje con tu búsqueda. Cuando quieras, me dices y lo desactivo.",
        max_length=300,
        description="Confirmación cuando el cliente activa las alertas y ya autorizó recibir mensajes",
        json_schema_extra={"mensaje": "whatsapp"},
    )
    texto_alertas_sin_autorizacion: str = Field(
        default="Anoté que quieres alertas. Para escribirte avisos necesito que el equipo registre tu autorización; en cuanto esté, te aviso cuando salga algo para ti.",
        max_length=300,
        description="Cuando activa las alertas pero aún no autoriza recibir mensajes de promoción",
        json_schema_extra={"mensaje": "whatsapp"},
    )
    texto_alertas_desactivadas: str = Field(
        default="Listo, desactivé las alertas. No te escribiré más avisos de inmuebles nuevos.",
        max_length=200,
        description="Confirmación cuando el cliente desactiva las alertas",
        json_schema_extra={"mensaje": "whatsapp"},
    )

    # --- Mercado e inventario (HU-INMO-41). Solo describen el inventario del negocio; ningún texto va al cliente.
    mercado_dias_estancado: int = Field(
        default=60,
        ge=1,
        le=730,
        description="Días publicado sin visitas para que un inmueble aparezca como estancado en Mercado",
    )
    mercado_min_muestra_atipicos: int = Field(
        default=8,
        ge=4,
        le=200,
        description="Inmuebles mínimos de una zona, tipo y operación para marcar precios atípicos al importar",
    )

    @field_validator("texto_preguntar_visita", "texto_preguntar_cambio_visita")
    @classmethod
    def _dice_que_se_confirma(cls, texto: str) -> str:
        """El «sí» del cliente vale por lo que leyó: la pregunta siempre nombra el inmueble, el día y la hora."""
        faltan = [v for v in ("{inmueble}", "{fecha}", "{hora}") if v not in texto]
        if faltan:
            raise ValueError(f"A la pregunta le falta {', '.join(faltan)}")
        return texto

    @field_validator("cma_pesos")
    @classmethod
    def _factores_conocidos(cls, pesos: dict[str, int]) -> dict[str, int]:
        """Un factor mal escrito sumaría peso sin aportar puntos y bajaría el máximo por debajo de 100 sin avisar."""
        conocidos = {"ubicacion", "estrato", "area", "tipo", "habitaciones_banos", "antiguedad", "parqueaderos", "frescura"}
        desconocidos = set(pesos) - conocidos
        if desconocidos:
            raise ValueError(f"Factores desconocidos en cma_pesos: {sorted(desconocidos)}")
        return pesos


async def config_del_negocio() -> InmobiliarioConfig:
    """La configuración del pack para el negocio actual (la de `tenant_scope`), o la de fábrica si aún no tiene fila."""
    from core.plugin_manager import plugin_manager

    cargada = await plugin_manager.load_config("pack_inmobiliario")
    return cargada if isinstance(cargada, InmobiliarioConfig) else InmobiliarioConfig()
