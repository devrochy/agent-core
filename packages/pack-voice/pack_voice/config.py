"""Configuración del pack de respuestas por voz (ADR-0197)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import ConfigDict, Field, SecretStr, model_validator

from core.mcp.types import BasePluginConfig


class VoiceConfig(BasePluginConfig):
    # Con valor obligatorio, el formulario no ofrece dejarlos en blanco.
    model_config = ConfigDict(json_schema_extra={"required": ["respuesta", "modo"]})

    respuesta: Literal["voz", "texto_y_voz", "solo_texto"] = Field(
        default="texto_y_voz",
        title="Cómo responde",
        description="Con «Solo voz», una respuesta larga o con enlaces, correos o números de cuenta también va escrita.",
        json_schema_extra={
            "x-enumLabels": {"voz": "Solo voz", "texto_y_voz": "Texto y voz", "solo_texto": "Solo texto"}
        },
    )
    modo: Literal["siempre", "mixto"] = Field(
        default="mixto",
        title="Cuándo usa la voz",
        description="«A veces» alterna con respuestas escritas según el porcentaje de abajo. No aplica en «Solo texto».",
        json_schema_extra={"x-enumLabels": {"siempre": "Siempre", "mixto": "A veces"}},
    )
    solo_si_cliente_manda_audio: bool = Field(
        default=True,
        description="Solo responder con voz si el cliente mandó una nota de voz en los mensajes que se contestan.",
    )
    probabilidad_voz: int = Field(
        default=50,
        ge=0,
        le=100,
        description="Porcentaje de respuestas con voz cuando se usa «A veces».",
    )
    evitar_voz_seguida: bool = Field(
        default=True,
        description="Si la respuesta anterior fue una nota de voz, esta sale solo en texto.",
    )
    max_caracteres: int = Field(
        default=600,
        ge=50,
        le=4000,
        description="Respuestas más largas que este tope salen solo en texto.",
    )
    provider: Literal["openai"] = Field(
        default="openai",
        description="Proveedor de síntesis de voz.",
    )
    model: str = Field(
        default="tts-1",
        description="Modelo de voz de OpenAI (tts-1, tts-1-hd o gpt-4o-mini-tts).",
    )
    voice: str = Field(
        default="alloy",
        description="Voz de OpenAI (alloy, echo, fable, onyx, nova, shimmer…).",
    )
    speed: float = Field(
        default=1.0,
        ge=0.25,
        le=4.0,
        description="Velocidad de la voz (0.25 a 4.0).",
    )
    api_key: SecretStr = Field(
        default=SecretStr(""),
        description="Llave propia de OpenAI (BYOK). Vacío = llave de plataforma.",
    )

    @model_validator(mode="before")
    @classmethod
    def _config_anterior(cls, datos: Any) -> Any:
        """Lo guardado antes de `respuesta` lo decían tres campos: `enabled`, `modo = "nunca"` e `incluir_texto`."""
        if not isinstance(datos, dict):
            return datos
        datos = dict(datos)
        encendida = datos.pop("enabled", True) and datos.get("modo") != "nunca"
        con_texto = datos.pop("incluir_texto", True)
        if datos.get("modo") == "nunca":
            datos["modo"] = "mixto"
        if "respuesta" not in datos:
            datos["respuesta"] = "solo_texto" if not encendida else "texto_y_voz" if con_texto else "voz"
        return datos
