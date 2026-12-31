"""Avisos por evento que declara un pack en `declared_avisos` (ADR-0157).

Contrato de un aviso (`AvisoDeclarado`):

- `evento`: `<pack sin "pack_">.<nombre>` (`inmobiliario.visita_realizada`). El prefijo hace imposible chocar con
  otro pack; además no puede repetir un evento ni un topic del core.
- `esquema`: modelo pydantic de TODO el payload del evento. Lleva `customer_id: UUID` y los ids de la clave de
  idempotencia; el resto de sus campos son el contexto del que salen las variables. Solo valores ya presentables
  (ADR-0157 §2): una dirección exacta no viaja si `revelar_direccion` no lo permite.
- `variables`: `{ruta: descripción}`. La raíz de cada ruta es un campo del esquema; `cliente.*` y `negocio.*` están
  reservadas (el core pone `cliente.nombre` desde la base).
- `clave_idempotencia`: plantilla `{campo}` sobre campos del esquema tipo id (uuid, entero o texto corto).
- `texto_respaldo`: campo `str` de la configuración del pack con el texto por defecto (ADR-0017).
- `destino` (ADR-0233): `whatsapp` (por defecto: la conversación de WhatsApp más reciente del cliente) o
  `conexion_restringida_del_agente`: el esquema lleva `agent_id: UUID` y sale solo por la conexión restringida que
  atiende ese agente, a un contacto autorizado, también por Telegram y QR.
- `categoria`: `utilidad` (por defecto) o `marketing` (HU-CHAN-03, ADR-0229). Un aviso de marketing solo sale a quien
  tiene consentimiento `promociones` vigente, siempre como plantilla `MARKETING` aprobada (nunca texto libre), dentro
  del plan que incluye campañas completas y sin pasar el tope semanal por cliente.
- `tope_semanal`: solo en `marketing`; campo `int` (>= 1) de la config del pack con el máximo de plantillas de
  marketing por cliente en 7 días. Vacío = el tope por defecto del core (1).

El core los valida y los registra al activar el pack (`core/gateway/aviso_registry.py`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

CATEGORIA_UTILIDAD = "utilidad"
CATEGORIA_MARKETING = "marketing"
CATEGORIAS = (CATEGORIA_UTILIDAD, CATEGORIA_MARKETING)
DESTINO_WHATSAPP = "whatsapp"
DESTINO_RESTRINGIDO_DEL_AGENTE = "conexion_restringida_del_agente"
DESTINOS = (DESTINO_WHATSAPP, DESTINO_RESTRINGIDO_DEL_AGENTE)


@dataclass(frozen=True)
class AvisoDeclarado:
    evento: str
    esquema: type[BaseModel]
    variables: Mapping[str, str]
    clave_idempotencia: str
    texto_respaldo: str
    categoria: str = "utilidad"
    tope_semanal: str = ""
    destino: str = DESTINO_WHATSAPP

    def manifiesto(self) -> dict[str, Any]:
        """Forma determinista del aviso para `provides.avisos` (el hash del pack la incluye)."""
        forma: dict[str, Any] = {
            "evento": self.evento,
            "variables": {k: self.variables[k] for k in sorted(self.variables)},
            "clave_idempotencia": self.clave_idempotencia,
            "texto_respaldo": self.texto_respaldo,
            "esquema": self.esquema.model_json_schema(),
        }
        if self.categoria != CATEGORIA_UTILIDAD:  # solo si no es el valor por defecto: los hashes de los avisos de utilidad no cambian
            forma["categoria"] = self.categoria
            forma["tope_semanal"] = self.tope_semanal
        if self.destino != DESTINO_WHATSAPP:  # idem: no cambia los hashes de los demás packs
            forma["destino"] = self.destino
        return forma
