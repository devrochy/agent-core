"""Configuración de pack-inmobiliario (Pydantic → formulario automático en el panel).

HU-INMO-10 trae la parte que usa el inventario: país, moneda, ciudad, el vocabulario de tipos y características, y la
privacidad de la dirección. Los pesos de scoring, la geocodificación, las visitas y los arriendos se suman en sus HU
(design.md «Configuración»); este esquema solo crece añadiendo campos con valor por defecto.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field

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
