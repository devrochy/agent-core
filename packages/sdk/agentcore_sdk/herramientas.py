"""Lo que un pack declara y recibe para sus tools: `MCPTool`, `BaseSkill`, `ToolContext` y los tipos de confirmación.

`core.mcp.types` reexporta estos mismos objetos: son una sola clase para el core y para todos los packs.
"""

from __future__ import annotations

import re
import uuid
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from agentcore_contracts import SideEffect


class Http(Protocol):
    """La salida a red de una tool, acotada a su allowlist (ADR-0052). La implementa `core.mcp.types.ScopedHttp`."""

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]: ...


class Sandbox(Protocol):
    """Estado ficticio de la prueba del panel (HU-ARCH-14). La implementa `core.mcp.sandbox.SandboxPrueba`."""

    async def guardar(self, espacio: str, clave: str, valor: dict[str, Any]) -> None: ...
    async def leer(self, espacio: str, clave: str) -> dict[str, Any] | None: ...
    async def listar(self, espacio: str) -> list[dict[str, Any]]: ...
    async def buscar(self, espacio: str, campo: str, valor: Any) -> dict[str, Any] | None: ...
    async def siguiente(self, nombre: str) -> int: ...


# handler(arguments, context) -> resultado JSON-serializable
ToolHandler = Callable[[dict[str, Any], "ToolContext"], Awaitable[dict[str, Any]]]
# simulador(arguments, context) -> resultado ficticio para el canal `test` (HU-ARCH-14)
SimuladorFn = Callable[[dict[str, Any], "ToolContext"], Awaitable[dict[str, Any]]]
GuardrailFn = Callable[[str, list[dict[str, Any]]], Awaitable["GuardrailResult"]]
AfirmacionesFn = Callable[[], Awaitable[list["Afirmacion"]]]
# fuente(conversation_id, customer_id) -> referencias vigentes de la conversación (ADR-0130)
ReferenciasFn = Callable[[uuid.UUID, uuid.UUID], Awaitable[list["Referencia"]]]
# resolver de un dato de procedimiento (ADR-0113 §1, HU-AOS-05): (valor, contexto, datos) -> veredicto
ValidarDatoFn = Callable[[Any, "ToolContext", dict[str, Any]], Awaitable["ResolverResult"]]
# candidatos de un dato (`candidates.source: resolver:`): (contexto, datos) -> ids que el cliente elige
CandidatosFn = Callable[["ToolContext", dict[str, Any]], Awaitable[list[str]]]
# resumen de confirmación de una acción de un pack (HU-AOS-07, adenda HU-AOS-09 de ADR-0113):
# (args firmados, contexto) -> datos que el cliente confirma, o None si no hay un resumen fiel
ResumenFn = Callable[[dict[str, Any], "ToolContext"], Awaitable["list[DatoDeResumen] | None"]]
# lo que falta antes de pedir esa confirmación (adenda 2026-12-22 de ADR-0113): (args, contexto, datos de la tarea,
# nombres de los datos que el procedimiento puede guardar) -> respuesta para el modelo con lo que falta, o None.
# `missing_fields` (lista de esos nombres) la lee el motor para pedirlos una etapa antes, y ahí `args` llega vacío
# (adenda 2026-12-28). `inside_of` ({dato que falta: dato guardado que puede traerlo}) también es solo para el motor (adenda c)
RequisitosFn = Callable[
    [dict[str, Any], "ToolContext", Mapping[str, Any], frozenset[str]], Awaitable["dict[str, Any] | None"]
]

# (args, contexto, lo último que le escribió el agente al cliente) -> ¿ese mensaje le preguntó por ESTA acción?
# (adenda 2026-12-22 de ADR-0050). Compara con el estado del servidor y, ante la duda, responde False.
YaPreguntadaFn = Callable[[dict[str, Any], "ToolContext", str], Awaitable[bool]]


@dataclass(frozen=True)
class PreguntaDelSistema:
    """Cómo pregunta el sistema por una acción antes de ejecutarla (segunda adenda 2026-12-22 de ADR-0050).

    `elegir(contexto, respuesta, ofrecido)`: los argumentos de la acción si `respuesta` (lo que escribió el cliente) elige,
    sin ambigüedad, algo que el servidor ofreció y que está en `ofrecido` (lo último que leyó); si no, None.
    `redactar(argumentos, contexto)`: el texto para el cliente con los datos del servidor, o None si ya no se puede hacer."""

    elegir: Callable[[ToolContext, str, str], Awaitable[dict[str, Any] | None]]
    redactar: Callable[[dict[str, Any], ToolContext], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class ResumenSupresion:
    """Qué tocó un pack al suprimir los datos de un titular (ADR-0164): tablas y conteos, NUNCA datos."""

    tablas: Mapping[str, int] = field(default_factory=dict)
    claves_redis: int = 0
    # Lo que la ley obliga a conservar (p. ej. contratos vigentes): tabla → motivo. Se informa, no se toca.
    conservado: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class VoicePlan:
    """Lo que pide la política para ESTE turno (ADR-0197).

    `include_text` viene de la configuración del negocio: si es True, el texto se
    envía primero y la nota de voz después. `plugin_id` lo completa el host.
    """

    include_text: bool = True
    plugin_id: str = ""


@dataclass(frozen=True, slots=True)
class VoiceSynthesis:
    """Audio listo para enviar como nota de voz (pack-voice, ADR-0197).

    `audio_url` es la URL firmada del archivo guardado con el controlador único
    (ADR-0085); el adaptador del canal la usa para enviar la nota.
    """

    audio_key: str
    audio_url: str
    mimetype: str = "audio/ogg"
    duration_s: float = 0.0


# La política decide si ESTE turno va con voz; el sintetizador produce el audio.
# Ambos se registran por plugin en `MCPHost` (ADR-0197).
VoicePolicyFn = Callable[[uuid.UUID, str], Awaitable[VoicePlan | bool | None]]
VoiceSynthesizerFn = Callable[[uuid.UUID, str], Awaitable[VoiceSynthesis | None]]


@dataclass
class ToolContext:
    """Contexto inyectado por el core al ejecutar una tool.

    El LLM NUNCA ve estos valores: el orchestrator los inyecta
    (mismo principio que agent-sale: conversation_id/idempotency_key son del core).

    `http` (ADR-0052) es la única salida a red que una tool puede usar: acotada a
    una allowlist de dominios. Nunca se entrega el pool de Postgres ni `environ`.
    """

    conversation_id: uuid.UUID
    customer_id: uuid.UUID
    idempotency_key: str
    channel: str
    http: Http | None = None
    # `memory.writeNamespaces` del agente v3 que corre la tool (ADR-0114 §3, HU-AOS-36).
    # None = runtime legacy: no se chequea (sin cambio de conducta con las banderas apagadas).
    write_namespaces: frozenset[str] | None = None
    # Identidad del agente v3 en foco y su bloque `knowledge` congelado (ADR-0145 §5, enmienda de
    # ADR-0118): el core los inyecta desde la release del turno; el LLM nunca los elige. None en el
    # runtime legacy o sin release. Un pack los lee para acotar lo suyo al agente que responde.
    agent_id: uuid.UUID | None = None
    agent_version_id: uuid.UUID | None = None
    knowledge: Mapping[str, Any] | None = None
    # Estado efímero de la prueba del panel (HU-ARCH-14): solo se inyecta con `channel == "test"`.
    # Los simuladores guardan/leen aquí cotizaciones, pedidos, citas, etc. sin tocar la base.
    sandbox: Sandbox | None = None
    # Identidad del cliente que escribe (la fija el core desde el canal; el LLM no la elige). Claves:
    # `customer_id` y `conversation_id` (ids internos, siempre) y `customer_phone` y `customer_external_id`
    # (SOLO en WhatsApp y Telegram, donde el proveedor los verifica; en `web`/`test` los declara el visitante
    # y no se emiten). Las tools declarativas la usan en `{ctx.<clave>}` (ver `core.mcp.declarative`).
    identidad_cliente: Mapping[str, str] | None = None


@dataclass(frozen=True)
class RegistroCreado:
    """Lo que una tool crea en el negocio (HU-AOS-47, ADR-0140): el core guarda su procedencia
    (qué agente, conexión y turno lo crearon) en `agent_record_origins` sin conocer las tablas
    ni el vocabulario del pack.

    - `kind`: tipo de registro (`pedido`, `lead`, `cita`, `promesa`…), texto corto del pack.
    - `id_key`: clave del resultado con el id del registro.
    - `label_key`: clave opcional con una referencia PÚBLICA (número de pedido); nunca datos
      personales del cliente.
    - `es_nuevo`: el pack decide si el resultado es un registro recién creado (y no uno que ya
      existía o un duplicado por reintento). El core solo descarta antes lo que trae `error` u
      `ok: false`.
    """

    kind: str
    id_key: str
    es_nuevo: Callable[[dict[str, Any]], bool]
    label_key: str | None = None


@dataclass
class MCPTool:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema: {"type": "object", "properties": {...}, "required": [...]}
    handler: ToolHandler
    plugin_id: str = ""  # lo completa el MCPHost al registrar
    scopes: list[str] = field(default_factory=list)  # scopes que requiere (ADR-0019)
    # Tipos de conexión activos que la tool necesita para ofrecerse/ejecutarse
    # (ADR-0072; ej. ["google_calendar"]). Ortogonal a packs/salud/scopes.
    requires_connection_types: list[str] = field(default_factory=list)
    # Gating condicional (ADR-0084): si se define, decide POR REQUEST si la tool
    # puede ofrecerse, recibiendo los tipos de conexión activos del tenant. Se usa
    # cuando el requisito depende de la config del pack (p. ej. pack-calendar en
    # modo `interno` no necesita Google; en modo `google` sí). Tiene prioridad
    # sobre `requires_connection_types`.
    connection_predicate: Callable[[set[str]], Awaitable[bool]] | None = None
    # Tools del core que se ofrecen aunque ninguna sección del flujo las nombre
    # (memoria, perfil, escalamiento, correo, suscripciones; HU-FWK-01, ADR-0109).
    # Siguen sujetas a `requires_connection_types`/`connection_predicate`.
    always_available: bool = False
    # HU-AOS-47 (ADR-0140): si la tool crea un registro del negocio, cómo reconocerlo para
    # guardar su procedencia. No entra al manifiesto de la release (`core/releases/packs.py`).
    crea_registro: RegistroCreado | None = None
    # Qué se guarda del resultado en `audit_log` (ADR-0145 §4): por defecto, el resultado
    # completo. Una tool que devuelve contenido que se puede borrar (fragmentos de documentos)
    # guarda solo ids y puntajes. El LLM sigue recibiendo el resultado completo.
    resumen_de_auditoria: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    # HU-AOS-19 (adenda de ADR-0116 §5): la tool solo lee (no escribe registros, memoria ni
    # efectos externos). Solo una tool marcada puede responder una consulta entre agentes
    # (fail-closed: sin la marca, no se ofrece). La declara quien la escribe.
    solo_lectura: bool = False
    # ADR-0235 (HU-TDA-12): la única página del chat web donde existe (`BaseModule.superficies_de_chat`); "" = en todas.
    solo_en_superficie: str = ""
    # Con ella, quien ya puede usar esta otra acción también puede usar la tool, sin publicar otra versión del agente
    # (excepción a ADR-0118 §3): un permiso mayor da uno menor. Solo cuenta junto a `solo_en_superficie`.
    concedida_por: str = ""
    # HU-ARCH-14 (D-SPEC-02-3): la tool escribe en tablas del negocio o en un sistema externo.
    # En el canal `test` el host NO ejecuta el handler: usa `simular` o falla cerrado.
    side_effects: bool = False
    # Implementación ficticia para el canal `test`. Devuelve el mismo contrato que el handler,
    # marcado `simulado=True` por el host. Puede usar `context.sandbox` para multi-turno.
    simular: SimuladorFn | None = None
    # Única excepción deliberada: escribe, pero solo sobre el cliente sintético de la prueba
    # (`channel == "test"`), que no cuenta y se purga al cerrar. Memoria/perfil del cliente.
    permite_en_prueba: bool = False
    # SPEC-40 (ADR-0172 §5): la tool puede ser la acción de una opción directa (un toque del
    # cliente la ejecuta sin LLM). Fail-closed: lo declara SOLO quien escribe la tool, y solo si
    # es de lectura o de escritura reversible; nada financiero ni destructivo en v1 (D-SPEC-40-3).
    # Es necesario pero no suficiente: además hace falta binding explícito y habilitado, pack
    # activo y que ningún procedimiento habilitado la gobierne.
    apta_para_opcion: bool = False
    # SPEC-40 y HU-ARCH-36: acción con efecto que el cliente debe confirmar antes de ejecutarse,
    # aunque la definición de la opción o el binding no lo pidan. En el bucle solo aplica a las
    # tools registradas: las declarativas POST nacen `sensible` (para opciones) y quedan fuera.
    sensible: bool = False
    # Adenda 2026-12-22 de ADR-0050: el modelo a veces pregunta «¿confirmas…?» antes de llamar la acción. Si se define
    # y el cliente contestó «sí» a ese mensaje, la primera llamada ejecuta solo si esta función reconoce en él la misma
    # acción con los mismos datos (`core/kernel/confirmacion_pendiente.py`). Sin ella, siempre se pide confirmar.
    ya_preguntada: YaPreguntadaFn | None = None
    # Adenda 2027-01-01 de ADR-0050: cómo se ve, en el mensaje del modelo, la pregunta por esta acción («¿Confirmas que
    # cancelo tu cita?»). Si la hace sin haber llamado la acción, el core le pide llamarla en ese mismo turno para que el
    # pendiente quede abierto: aquí no se confirma ni se ejecuta nada. Solo para tools `sensible`.
    pregunta_propia: re.Pattern[str] | None = None
    # Segunda adenda 2026-12-22 de ADR-0050: la pregunta la escribe el servidor (`core/kernel/pregunta_del_sistema.py`).
    pregunta: PreguntaDelSistema | None = None
    # ADR-0207 §2 (HU-AOS-92): efecto de la acción para procedimientos, cambio de release y catálogo: `read` (solo
    # lee), `write` (escribe algo reversible en la base del negocio) o `irreversible` (mueve dinero, envía algo fuera
    # o cancela). Se declara a mano: NO se deduce de `side_effects`, que es otra cosa (el canal `test`). `None` se
    # trata como irreversible (fail-closed) y el test de contrato exige que ninguna tool de la plataforma lo deje así.
    side_effect: SideEffect | None = None


@dataclass
class MCPResource:
    """Recurso de solo lectura que un plugin expone (estándar MCP)."""

    uri: str
    name: str
    description: str
    reader: Callable[[], Awaitable[str]]
    plugin_id: str = ""


@dataclass
class GuardrailResult:
    passed: bool
    reason: str = ""
    retry_instruction: str = ""  # instrucción correctiva para el reintento del LLM


@dataclass
class Guardrail:
    name: str
    fn: GuardrailFn
    priority: int = 10  # menor = se evalúa primero
    plugin_id: str = ""
    # Texto para personas en Configuración (SPEC-37): nombre legible y qué evita. No es prompt.
    etiqueta: str = ""
    explicacion: str = ""


@dataclass(frozen=True)
class Afirmacion:
    """Afirmación de cierre que declara un pack para el verificador del core
    (ADR-0119, HU-ARCH-29): frases que dan por hecha una acción y las tools que
    la respaldan.

    - `patron`: lo compila el pack. Las frases que configura un negocio
      (`completion_claims_custom`, ADR-0025) llegan siempre escapadas, nunca
      como regex crudo.
    - `tools`: alguna tiene que haber terminado bien en el turno actual.
    - `basta_url`: también la respalda cualquier tool del turno que haya
      devuelto una URL (un link de pago lo puede dar el pedido, la suscripción
      o pagos en línea; así el pack no lista tools de otros packs).
    - `datos`: con el motor de procedimientos activo, también la respalda que el
      motor haya fijado en este turno alguno de esos datos de la tarea en foco
      (`actualizar_tarea` aceptado: validado y, si es personal, dicho por el
      cliente). "Anoté tu dirección" es verdad aunque no corra `crear_lead`.

    El verificador descarta solo las preguntas, las negaciones y los
    condicionales ("para generar el link…"): eso es español genérico y vive en
    el core, no en cada pack.
    """

    label: str
    patron: re.Pattern[str]
    tools: frozenset[str] = frozenset()
    basta_url: bool = False
    datos: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Referencia:
    """Referencia vigente de la conversación que un pack aporta al prompt (ADR-0130):
    el id real de lo que el cliente está negociando, leído del estado actual de las
    tablas del pack (p. ej. la cotización en curso y su total).

    - `tipo` y las claves de `datos`: minúsculas y `_`.
    - Valores: UUID, número o un texto corto de letras, dígitos, `_`, `-` y `.` (un
      estado, un número público). Nada de texto libre del cliente ni del negocio (invariante 7).

    El core sanea y arma la línea del prompt (`core/orchestrator/referencias.py`); lo
    que no cumple se descarta. Cómo usarla lo dice el playbook del pack.
    """

    tipo: str
    datos: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class ResolverResult:
    """Veredicto de un *resolver* de datos (ADR-0113 §1, HU-AOS-05).

    - `ok=True`: el dato es válido; `value` es el valor normalizado que se guarda (p. ej. el
      id de la variante para "el premium"). `None` = se guarda el valor tal como llegó.
    - `ok=False`: `error` es un mensaje en lenguaje claro para el modelo (el dato no se guarda).
      Lo escribe la habilidad, nunca el cliente.
    """

    ok: bool
    value: Any = None
    error: str = ""


@dataclass(frozen=True)
class DatoDeResumen:
    """Una línea del resumen que el cliente confirma (HU-AOS-07). Lo arma el pack desde SU
    estado (p. ej. la cotización vigente), nunca desde el texto del modelo. El core muestra
    `nombre` como rótulo y sanea `valor` (`core/kernel/confirmacion.py`); `es_monto` va con el
    formato de dinero y nunca se recorta.

    `documento_aceptado` (adenda 2026-10-13 de ADR-0113 y de ADR-0125): `valor` es el enlace https
    de un documento que el cliente ACEPTA al confirmar (términos, privacidad, DPA). El kernel lo
    muestra bajo "Al confirmar aceptas:", sin recortar el enlace; si no es un enlace https ASCII,
    el resumen no sale (`sin_resumen`). Úsalo solo para eso: el rótulo dice que se acepta."""

    nombre: str
    valor: Any
    es_monto: bool = False
    documento_aceptado: bool = False


@dataclass(frozen=True)
class Resolver:
    """Funciones del servidor de una habilidad que validan o proponen un dato de un
    procedimiento. Reciben solo `ToolContext` (invariante 6) y no tienen efectos."""

    name: str
    validar: ValidarDatoFn | None = None
    candidatos: CandidatosFn | None = None
    plugin_id: str = ""


class BaseSkill(ABC):
    """Agrupación semántica de tools. Ej: LeadSkill agrupa crear_lead + calificar_lead."""

    name: str = "skill"
    description: str = ""
    # Palabras clave que el SkillRouter usa para decidir relevancia por turno.
    # Lista vacía = la skill siempre está activa.
    keywords: list[str] = []

    @abstractmethod
    def get_tools(self) -> list[MCPTool]: ...
