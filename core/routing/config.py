"""Configuración del ruteo (HU-INMO-35, ADR-0163).

Es solo de plataforma y vive aparte de `core.config.Settings`, como `core/geocoding/config.py`: no es configuración del
negocio (una URL elegida por un negocio abriría SSRF y chocaría con la `network_allowlist` estática). Cada perfil de OSRM
es un dataset y un proceso `osrm-routed` distinto, así que cada modo tiene su propia URL: v1 solo trae el perfil carro y
bici y a pie se agregan si el VPS lo permite.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class RoutingSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # `fake` (tiempos deterministas por distancia en línea recta) solo existe fuera de producción: con `APP_ENV=production`
    # se trata como `none` (molde de `core/llm/embeddings.py`: nunca se le inventa un tiempo a un cliente real).
    provider: Literal["none", "osrm", "fake"] = Field(default="none", alias="ROUTING_PROVIDER")
    base_url: str = Field(default="", alias="ROUTING_BASE_URL")  # perfil carro
    base_url_bici: str = Field(default="", alias="ROUTING_BASE_URL_BICI")
    base_url_pie: str = Field(default="", alias="ROUTING_BASE_URL_PIE")
    timeout_seconds: float = Field(default=3.0, alias="ROUTING_TIMEOUT_SECONDS", gt=0, le=30)


@lru_cache
def get_routing_settings() -> RoutingSettings:
    return RoutingSettings()
