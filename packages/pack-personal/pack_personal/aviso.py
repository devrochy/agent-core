"""El aviso de un recordatorio (ADR-0157 y ADR-0233): lo que el pack declara al core.

El core lo envía SOLO por la conexión restringida donde atiende ese agente y a un contacto autorizado. Aquí no hay
envío: el pack emite el evento y el core decide la conversación, la ventana y la plantilla.
"""

from __future__ import annotations

import uuid
from typing import ClassVar

from pydantic import BaseModel, Field

from core.gateway.aviso_registry import DESTINO_RESTRINGIDO_DEL_AGENTE, AvisoDeclarado

EVENTO = "personal.recordatorio"


class PersonalConfig(BaseModel):
    """Todos con valor por defecto: el pack no exige configurarse."""

    model_config: ClassVar[dict[str, str]] = {"extra": "ignore"}

    texto_recordatorio: str = Field(
        default="⏰ Recordatorio: {recordatorio.detalle}. Vence el {recordatorio.fecha}.",
        description="Texto del aviso cuando no sale como plantilla",
        json_schema_extra={"mensaje": "whatsapp", "format": "textarea"},
    )


class Recordado(BaseModel):
    titulo: str
    fecha: str
    detalle: str  # título y, si lo hay, el monto; nunca vacío


class RecordatorioAvisado(BaseModel):
    customer_id: uuid.UUID
    agent_id: uuid.UUID
    recordatorio_id: uuid.UUID
    momento: str
    recordatorio: Recordado


AVISOS: list[AvisoDeclarado] = [
    AvisoDeclarado(
        evento=EVENTO,
        esquema=RecordatorioAvisado,
        variables={
            "cliente.nombre": "Nombre de la persona",
            "recordatorio.titulo": "Qué se paga",
            "recordatorio.fecha": "Fecha del pago",
            "recordatorio.detalle": "Qué se paga y cuánto",
        },
        clave_idempotencia="{recordatorio_id}:{momento}",
        texto_respaldo="texto_recordatorio",
        destino=DESTINO_RESTRINGIDO_DEL_AGENTE,
    )
]
