"""Registro de avisos por evento declarados por los packs (HU-INMO-04, ADR-0157).

`EVENTOS` (kernel) es la lista de avisos del core. Un pack puede declarar los suyos en `declared_avisos` (como
`declared_skills`): el manifiesto (`provides.avisos`) y el runtime leen esa misma declaración, y `plugin_manager`
la registra aquí al activar el pack. El core nunca importa un pack por nombre (invariante 5).

Módulo liviano a propósito (dataclass, pydantic y el catálogo del kernel): sin base de datos ni `plugin_manager`.
El cálculo por negocio (qué packs tiene) vive en `event_notices.eventos_del_negocio`.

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

Los avisos de pack salen solo por el outbox (`emit_domain_event`): un `event_bus.emit` directo los mandaría en
línea y sin reintento. Con el destino por defecto, solo por WhatsApp: ni QR ni canales de texto (un aviso de cobro
de un pack saldría fuera del horario legal por QR).
"""

from __future__ import annotations

import re
import string
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from core.kernel.mensajes import EVENTOS
from core.shared.exceptions import PluginError

_EVENTO = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")
_RUTA = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
_RESERVADAS = ("cliente.", "negocio.")
_TIPOS_DE_ID = (uuid.UUID, int, str)
CATEGORIA_UTILIDAD = "utilidad"
CATEGORIA_MARKETING = "marketing"
CATEGORIAS = (CATEGORIA_UTILIDAD, CATEGORIA_MARKETING)
DESTINO_WHATSAPP = "whatsapp"
DESTINO_RESTRINGIDO_DEL_AGENTE = "conexion_restringida_del_agente"
DESTINOS = (DESTINO_WHATSAPP, DESTINO_RESTRINGIDO_DEL_AGENTE)


class AvisoInvalido(PluginError):
    """El aviso que declara un pack no cumple el contrato: se rechaza al activar, no en el turno."""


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


def campos_de_clave(plantilla: str) -> list[str]:
    return [nombre for _, nombre, _, _ in string.Formatter().parse(plantilla) if nombre]


def topics_del_core() -> frozenset[str]:
    from core.shared import events

    return frozenset(v for k, v in vars(events).items() if k.startswith("ON_") and isinstance(v, str))


def prefijo_de(plugin_id: str) -> str:
    return plugin_id.removeprefix("pack_") + "."


def validar(plugin_id: str, aviso: AvisoDeclarado, config_schema: Any | None) -> None:
    """Lanza `AvisoInvalido` si el aviso no cumple el contrato (ver el docstring del módulo)."""

    def falla(motivo: str) -> AvisoInvalido:
        return AvisoInvalido(plugin_id, f"Aviso {aviso.evento!r}: {motivo}")

    if not _EVENTO.fullmatch(aviso.evento) or not aviso.evento.startswith(prefijo_de(plugin_id)):
        raise falla(f"el evento debe llamarse «{prefijo_de(plugin_id)}<nombre>» (minúsculas, números y _)")
    if aviso.evento in EVENTOS or aviso.evento in topics_del_core():
        raise falla("choca con un evento del core")
    campos = aviso.esquema.model_fields
    if "customer_id" not in campos or campos["customer_id"].annotation is not uuid.UUID:
        raise falla("el esquema necesita `customer_id: UUID`")
    if aviso.destino not in DESTINOS:
        raise falla(f"destino {aviso.destino!r} desconocido (use {' o '.join(DESTINOS)})")
    if aviso.destino == DESTINO_RESTRINGIDO_DEL_AGENTE:
        if "agent_id" not in campos or campos["agent_id"].annotation is not uuid.UUID:
            raise falla("con este destino el esquema necesita `agent_id: UUID`")
        if aviso.categoria != CATEGORIA_UTILIDAD:
            raise falla("este destino solo admite avisos de utilidad")
    if not aviso.variables:
        raise falla("sin variables")
    for ruta in aviso.variables:
        if not _RUTA.fullmatch(ruta):
            raise falla(f"ruta mal formada: {ruta!r}")
        if ruta.startswith(_RESERVADAS) and ruta != "cliente.nombre":
            raise falla(f"la ruta {ruta!r} está reservada al core")
        if ruta != "cliente.nombre" and ruta.split(".", 1)[0] not in campos:
            raise falla(f"la raíz de {ruta!r} no es un campo del esquema")
    clave = campos_de_clave(aviso.clave_idempotencia)
    if not clave:
        raise falla("la clave de idempotencia no usa ningún campo")
    for nombre in clave:
        info = campos.get(nombre)
        if info is None or info.annotation not in _TIPOS_DE_ID:
            raise falla(f"el campo {nombre!r} de la clave no es un id (uuid, entero o texto) del esquema")
    texto = (getattr(config_schema, "model_fields", {}) or {}).get(aviso.texto_respaldo)
    if texto is None or texto.annotation is not str:
        raise falla(f"`texto_respaldo` {aviso.texto_respaldo!r} no es un campo de texto de la config del pack")
    if aviso.categoria not in CATEGORIAS:
        raise falla(f"categoría {aviso.categoria!r} desconocida (use {' o '.join(CATEGORIAS)})")
    if aviso.tope_semanal:
        if aviso.categoria != CATEGORIA_MARKETING:
            raise falla("`tope_semanal` solo aplica a los avisos de categoría marketing")
        tope = (getattr(config_schema, "model_fields", {}) or {}).get(aviso.tope_semanal)
        if tope is None or tope.annotation is not int:
            raise falla(f"`tope_semanal` {aviso.tope_semanal!r} no es un campo entero de la config del pack")


@dataclass
class AvisoRegistry:
    _avisos: dict[str, tuple[str, AvisoDeclarado]] = field(default_factory=dict)

    def registrar(self, plugin_id: str, avisos: Iterable[AvisoDeclarado], config_schema: Any | None) -> None:
        """Valida y registra TODOS o ninguno. Repetir el registro del mismo pack lo reemplaza (idempotente)."""
        avisos = list(avisos)
        vistos: set[str] = set()
        for aviso in avisos:
            validar(plugin_id, aviso, config_schema)
            if aviso.evento in vistos:
                raise AvisoInvalido(plugin_id, f"Aviso {aviso.evento!r} repetido")
            vistos.add(aviso.evento)
        self.quitar(plugin_id)
        for aviso in avisos:
            self._avisos[aviso.evento] = (plugin_id, aviso)

    def quitar(self, plugin_id: str) -> None:
        self._avisos = {e: v for e, v in self._avisos.items() if v[0] != plugin_id}

    def get(self, evento: str) -> tuple[str, AvisoDeclarado] | None:
        return self._avisos.get(evento)

    def rutas_de(self, packs: Iterable[str] | None = None) -> dict[str, dict[str, str]]:
        """`evento → {ruta: descripción}` de los avisos de `packs` (todos si es None)."""
        habilitados = None if packs is None else set(packs)
        return {
            evento: dict(aviso.variables)
            for evento, (plugin_id, aviso) in self._avisos.items()
            if habilitados is None or plugin_id in habilitados
        }


aviso_registry = AvisoRegistry()
