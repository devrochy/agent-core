"""Agentic Loop: el motor del asistente.

Por turno (hasta MAX_AGENT_ITERATIONS vueltas):
  1. Recall de memoria (3 capas) + selección de skills + system blocks.
  2. Difficulty routing (deepseek-flash con thinking off vs on).
  3. Llamada al LLM. Registro de tokens/costo/latencia en usage_ledger (ADR-0008).
  4. tool_use  -> ejecutar tools vía MCPHost (PluginError => auto-disable, el loop sigue).
  5. end_turn  -> guardrails -> ok? SafeExtras + respuesta final.
                            -> falla? 1 reintento correctivo; si reincide, escalar.
  6. refusal   -> escalar.

El LLM propone, las tools deciden (contra la BD), el core arbitra.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from sqlalchemy import func, select

from core.agents import procedencia
from core.agents.compiler import aviso_no_disponible
from core.agents.flow import confirmed_actions_v2, flujo_en_superficie, render_flow, resolve_flow
from core.agents.horario_agente import con_horario_del_agente
from core.agents.responses import load_response
from core.agents.turno import del_turno, enabled_packs, pack_de_la_tool, packs_que_gobiernan
from core.billing.nivel_ia import techo_del_negocio
from core.config import get_settings
from core.config_limites import leer_entero
from core.datos_cliente.ajustes import herramientas_activas as datos_del_cliente_activos
from core.datos_cliente.aviso_chat import texto_a_anexar as aviso_en_el_chat
from core.db.models import AppSettings, AuditLog, Conversation, Customer, Message, UsageLedger
from core.db.session import get_owned, get_session
from core.ia.gasto import conversation_spent
from core.kernel import confirmacion_pendiente, horario_de_servicio, pregunta_del_sistema
from core.kernel.confirmacion import imita_resumen
from core.kernel.decisions import (
    anotar_foco,
    anotar_uso,
    bloquear,
    en_turno,
    enrutar,
    marcar_neutral,
)
from core.kernel.ingress import QUOTA_EXHAUSTED_REPLY as QUOTA_EXHAUSTED_REPLY
from core.kernel.ingress import conversacion_bloqueada, politicas_del_turno
from core.kernel.opciones.lint import acciones_de_procedimientos
from core.kernel.procedures import comandos as comandos_del_hilo
from core.kernel.procedures.ejecucion import (
    VUELTAS_LIBRES_DE_COMANDOS,
    ContextoMotor,
    contexto_del_motor,
)
from core.kernel.release_del_turno import con_release, fijar_release_del_turno
from core.kernel.superficie import de_cliente
from core.llm import resolve_provider
from core.llm.difficulty_router import (
    DIFFICULTY_SCORE_THRESHOLD,
    LONG_MESSAGE_THRESHOLD,
    TURNOS_SIN_RESOLVER_THRESHOLD,
    route_model,
)
from core.llm.niveles import recortar
from core.llm.prompt_builder import (
    DEFAULT_TIMEZONE,
    PromptContext,
    bloque_dinamico,
    build_system_blocks,
)
from core.llm.types import BloqueDelTurno, LLMMessage, LLMResponse, LLMToolCall
from core.mcp.host import ejecutar_tool, mcp_host, new_tool_context
from core.mcp.translator import skills_summary, to_llm_schemas
from core.mcp.types import GuardrailResult, ScopedHttp, ToolContext
from core.media.ingesta import texto_para_agente
from core.media.pendientes import completar_audios
from core.memory import entity as entity_memory
from core.memory import notas as notas_del_equipo
from core.memory import relacion as relacion_con_modulos
from core.memory import vector as vector_memory
from core.memory import working as working_memory
from core.observability import metricas_negocio
from core.observability.tracing import get_tracer, span_attributes
from core.orchestrator.entrada_externa import desactivar_marca_en_mensajes_del_cliente
from core.orchestrator.escalation import ESCALATION_REPLY, VERIFYING_REPLY, escalate
from core.orchestrator.guardrails import MAX_GUARDRAIL_RETRIES, run_guardrails
from core.orchestrator.referencias import cargar_referencias
from core.orchestrator.safe_renderer import (
    TOOL_NAME_KEY,
    apply_safe_extras,
    con_avisos_obligatorios,
    extract_safe_extras,
    strip_reserved_keys,
)
from core.orchestrator.skill_router import select_relevant_skills
from core.orchestrator.verificador import (
    EstadoTareas,
    Modos,
    Veredicto,
    cargar_afirmaciones,
    desactivados_del_negocio,
    instruccion_correctiva,
    registrar_veredicto,
    verificar_seguro,
)
from core.shared import release_vigente, superficie
from core.shared.audit import record_audit
from core.shared.crypto import get_secret_box
from core.shared.exceptions import BusinessError, LLMProviderError, PluginError
from core.shared.logger import get_logger
from core.shared.release_vigente import AgenteCongelado, con_valores_de_release
from core.shared.tenant import get_current_tenant_id
from core.shared.test_mode import consumir_simulado, is_panel_test, is_test_channel, reset_simulado

log = get_logger(__name__)
# La vuelta que avisa de datos sin guardar no puede agotar el tiempo del turno: ya hay una respuesta lista.
_TIMEOUT_DEL_AVISO_S = 30.0

FALLBACK_REPLY = (
    "Disculpa, estoy teniendo un inconveniente técnico. "
    "Ya avisé a nuestro equipo para que te atienda una persona."
)

# Respaldo del reintento por `persona.maxLength` si el playbook `respuestas` no trae
# `## persona_max_length` (mismo patrón que `INSTRUCCION_GENERICA` del verificador).
INSTRUCCION_LARGO = (
    "Tu respuesta supera el largo máximo permitido ({max_length} "
    "caracteres). Resumila sin perder información importante."
)

# WhatsApp y canales similares no interpretan Markdown: un cliente ve
# "**Pollo Broaster**" literal, asteriscos incluidos, no negrita. La regla ya
# está en core/playbooks/reglas-operacion.md, pero confiar solo en que el LLM
# la siga siempre no es suficiente (mismo criterio que los guardrails de esta
# sesión: lo que se puede garantizar en código, no se deja solo al prompt) --
# esto es un strip determinístico de última línea, no un reemplazo del
# playbook.
_MARKDOWN_BOLD = re.compile(r"\*\*(.+?)\*\*")
_MARKDOWN_ITALIC = re.compile(r"(?<!\*)\*([^*\n]+?)\*(?!\*)")


def strip_markdown(text: str) -> str:
    text = _MARKDOWN_BOLD.sub(r"\1", text)
    return _MARKDOWN_ITALIC.sub(r"\1", text)


@dataclass
class TurnResult:
    text: str
    image_url: str | None = None
    escalated: bool = False
    # Confirmación armada por el kernel (HU-AOS-09): `text` ya es su versión de texto; egress
    # la envía con botón si el canal lo soporta. None en todo turno sin el motor activo.
    confirmacion: Any = None
    # HU-ARCH-14: el turno ejecutó al menos una tool en modo simulado (canal `test`).
    simulado: bool = False
    # Agente que contestó el turno. Va aquí porque la release del turno ya se cerró cuando egress entrega.
    agent_id: uuid.UUID | None = None


@dataclass
class _TurnUsage:
    """Acumula el uso LLM de UN turno para el usage_ledger (ADR-0008)."""

    # Total de entrada, lo cacheado incluido, en todos los proveedores (adenda HU-AOS-35).
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0  # solo lo leído de la caché
    cache_write_tokens: int = 0
    latency_ms: int = 0
    cost_usd: float = 0.0
    model: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    escalated: bool = False
    politica: Any = None  # `UsoDePolitica` del turno (HU-AOS-09), solo con el motor activo
    # Llave del turno para el crédito (ADR-0144): `byok` solo cobra el fee. Default seguro.
    key_mode: str = "platform"
    llamadas: int = 0  # llamadas al LLM del turno: sin ninguna no hay fee de turno de IA
    ledger_escrito: bool = False  # la fila del turno se escribe una sola vez (ruta normal o de excepción)

    def add(self, provider, response) -> None:  # type: ignore[no-untyped-def]
        uso = response.usage
        leidos = getattr(uso, "cache_read_tokens", 0)
        escritos = getattr(uso, "cache_write_tokens", 0)
        # El costo lo calcula el proveedor con su caché (`_response_cost`, ADR-0208 §13); aquí solo el
        # total que guarda el ledger: Anthropic no incluye lo cacheado en `input_tokens` (HU-AOS-35).
        incluido = getattr(uso, "input_includes_cache", True)
        self.input_tokens += uso.input_tokens + (0 if incluido else leidos + escritos)
        self.output_tokens += uso.output_tokens
        self.cached_tokens += leidos
        self.cache_write_tokens += escritos
        self.latency_ms += response.latency_ms
        costo = _response_cost(provider, response)
        self.cost_usd += costo
        self.model = response.model or self.model
        self.llamadas += 1
        metricas_negocio.llm_respuesta(
            response.model or getattr(provider, "model", ""),
            entrada=uso.input_tokens + (0 if incluido else leidos + escritos),
            salida=uso.output_tokens,
            cache_leido=leidos,
            cache_escrito=escritos,
            costo_usd=costo,
        )


async def _compilado_del_turno() -> Any:
    """`Compilado` del agente en foco de la release del turno, o None (legacy, sin foco o sin
    compilador). Un fallo inesperado no tumba el turno: se arma como siempre."""
    actual = release_vigente.vigente()
    if actual is None or actual.foco is None or actual.compilar is None:
        return None
    try:
        return await actual.compilar(actual.foco)
    except PermissionError:
        raise
    except Exception:
        log.warning("release_compilado_error", exc_info=True)
        return None


def _creditos_del_turno(usage: _TurnUsage) -> dict[str, Any]:
    """Créditos del turno al escribir el ledger (HU-BILL-04/06, ADR-0144).

    Sin llamadas al LLM (p. ej. `budget_exhausted` antes de la primera) no hay evento que cobrar:
    0 créditos. Si el cálculo falla, las columnas quedan en NULL y la fila se escribe igual: la
    fila (con su `cost_usd`) es la fuente de la facturación y nunca se pierde por esto."""
    try:
        from core.ia.tarifario import creditos_congelados

        return creditos_congelados(
            round(usage.cost_usd, 6), "llm_turn", usage.key_mode, hubo_gasto=usage.llamadas > 0  # type: ignore[arg-type]
        )
    except Exception:
        log.warning("usage_ledger_credits_failed")
        return {}


async def _write_usage_ledger(
    conversation_id: uuid.UUID,
    spec,  # type: ignore[no-untyped-def]
    usage: _TurnUsage,
    span=None,  # type: ignore[no-untyped-def]
) -> None:
    """Una fila append-only por turno. Best-effort: nunca interrumpe la respuesta.

    Idempotente por turno (`usage.ledger_escrito`): la ruta de excepción de `process_conversation` la
    vuelve a invocar sin duplicar la fila."""
    if usage.ledger_escrito:
        return
    usage.ledger_escrito = True
    try:
        anotar_uso(usage.input_tokens, usage.output_tokens, usage.cost_usd)  # turn_outcomes (HU-AOS-10)
        # Release y agente del turno (HU-AOS-15): NULL si el turno corrió sin release.
        release = release_vigente.vigente()
        agente = release.foco if release is not None else None
        if release is not None and release.efimera:
            # Prueba de un borrador (HU-AOS-72): sus ids no existen en la base; la fila de costo queda.
            release, agente = None, None
        fila = dict(
            tenant_id=get_current_tenant_id(),
            conversation_id=conversation_id,
            agent_spec_version=spec.version,
            connection_id=release.connection_id if release is not None else None,
            release_id=release.release_id if release is not None else None,
            agent_instance_id=agente.instance_id if agente is not None else None,
            agent_version_id=agente.version_id if agente is not None else None,
            model=usage.model or spec.model.primary,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=usage.cached_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            latency_ms=usage.latency_ms,
            cost_usd=round(usage.cost_usd, 6),
            tool_calls=usage.tool_calls or None,
            result={
                "escalated": usage.escalated,
                # Política de modelo por riesgo (HU-AOS-09): solo si hizo algo.
                **({"politica_modelo": usage.politica.como_dict()}
                   if usage.politica is not None and not usage.politica.vacio() else {}),
            },
        )
        creditos = _creditos_del_turno(usage)
        try:
            async with get_session() as session:
                session.add(UsageLedger(**fila, **creditos))
        except Exception as exc:
            if not creditos:
                raise
            # La fila (con su `cost_usd`) es la fuente de la facturación: si falla con los créditos
            # (migración 0096 sin aplicar, valor fuera de rango), se reintenta una vez sin ellos.
            # Sin traza: el error de la base trae los parámetros de la fila.
            log.warning("usage_ledger_credits_write_failed", error=type(exc).__name__)
            async with get_session() as session:
                session.add(UsageLedger(**fila))
    except Exception:
        log.warning("usage_ledger_write_failed")
    finally:
        if span is not None:
            span_attributes(
                span,
                cost_usd=usage.cost_usd,
                outcome="escalated" if usage.escalated else "ok",
                tool_calls=len(usage.tool_calls),
            )
            span.end()


@dataclass
class _CostoDelTurno:
    """Lo que hace falta para escribir el ledger si el turno revienta: lo registra el turno en cuanto
    tiene `usage` y el span."""

    conversation_id: uuid.UUID | None = None
    spec: Any = None
    usage: _TurnUsage | None = None
    span: Any = None

    async def asegurar_ledger(self) -> None:
        """Escribe el costo ya gastado si el turno aún no lo escribió. Sin llamadas al LLM no hay costo."""
        if self.usage is None or self.usage.ledger_escrito or self.usage.llamadas == 0:
            return
        await _write_usage_ledger(self.conversation_id, self.spec, self.usage, self.span)  # type: ignore[arg-type]


@con_release  # ranura de la release del turno (HU-AOS-14)
@en_turno(anota_resultado=True)  # decisión y resultado del turno (HU-AOS-10)
async def process_conversation(conversation_id: uuid.UUID, latest_message: str) -> TurnResult | None:
    """Un turno. Si revienta entre llamadas al LLM, el costo ya gastado igual llega al usage_ledger."""
    costo = _CostoDelTurno()
    try:
        with superficie.en(None):  # la fija el turno al cargar al cliente
            resultado = await _procesar_turno(conversation_id, latest_message, costo)
        if resultado is not None and (agente := release_vigente.agente_del_turno()) is not None:
            resultado.agent_id = agente.agent_id
        return resultado
    except BaseException:  # incluye CancelledError: el gasto ya ocurrió
        await costo.asegurar_ledger()
        raise


async def _procesar_turno(conversation_id: uuid.UUID, latest_message: str, costo: _CostoDelTurno) -> TurnResult | None:
    reset_simulado()
    settings = get_settings()

    async with get_session() as session:
        conversation = await session.get(Conversation, conversation_id)
        if conversation is None:
            return None
        customer = await session.get(Customer, conversation.customer_id)
        app_settings = (
            await session.execute(
                select(AppSettings).where(
                    AppSettings.tenant_id == get_current_tenant_id(),
                    AppSettings.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()

    if customer is None or await conversacion_bloqueada(conversation, customer):
        return None
    # La página desde la que escribe, si cambia lo que el agente puede hacer (ADR-0235, HU-TDA-12).
    superficie.fijar(await de_cliente(customer.external_id if conversation.channel == "web" else None))

    # ---------------- 0. Release del turno, sticky por episodio (ADR-0117 §4). El turno ejecuta la versión congelada
    # del agente en foco y el KernelSpec de la release sobre `AgentSpecV3` (ADR-0206 §1, HU-AOS-90).
    asignacion = await fijar_release_del_turno(conversation, texto=latest_message)  # texto: router de HU-AOS-17
    # Lead base (ADR-0205 §7): en toda conversación real, antes de los cortes por pausa, cuota o presupuesto, y
    # sin depender de que el foco tenga Captar leads. El aviso al dueño sí depende del foco (§9).
    from core.leads.asegurar import asegurar_en_el_turno

    await asegurar_en_el_turno(release_vigente.agente_del_turno(), customer, conversation)
    if asignacion is not None and asignacion.bloqueo is not None:
        # HU-ARCH-38: el especialista y el de por defecto están en pausa: sin LLM y sin respuesta.
        await bloquear(conversation, asignacion.bloqueo, status="silent")
        return None
    if release_vigente.sin_release():
        # v3 sin release activa: falla cerrado, sin respuesta (ADR-0191). Ya se registró
        # `release_missing`; la release 1 llega al alta de la conexión.
        log.warning("turno_sin_release", conversation_id=str(conversation.id))
        return None
    # Lo compilado del agente en foco, una vez por versión (HU-AOS-35, adenda de ADR-0117): el
    # agente del turno, el flujo de la release y los bloques fijos del prompt. None si no se pudo
    # compilar de forma determinista: el turno se arma como siempre.
    compilado = await _compilado_del_turno()
    spec = compilado.spec() if compilado is not None else del_turno()
    if spec is None:
        # La ranura no tiene agente en foco (otro negocio o sin release): falla cerrado, sin respuesta.
        log.warning("turno_sin_agente_en_foco", conversation_id=str(conversation.id))
        return None

    # Saldo de créditos con el colchón de las conversaciones abiertas (ADR-0208) y presupuesto agotado
    # (ADR-0015): políticas del kernel. Van después de fijar la release: el episodio ya está abierto.
    bloqueo = await politicas_del_turno(conversation, spec)
    if bloqueo is not None:
        if bloqueo.texto is None:
            return None
        return TurnResult(text=bloqueo.texto, escalated=bloqueo.escalado)

    # Notas de voz que llegaron en pausa y nadie contestó: se transcriben aquí, ya con saldo confirmado.
    latest_message = await completar_audios(conversation_id, app_settings, latest_message)

    # ---------------- 1. Memoria y contexto
    history = await _load_history(conversation_id, short_term_turns=spec.memory.shortTermTurns)
    recent_context = " ".join(m.content for m in history[-6:] if m.content)
    history_tool_results = await _historical_tool_results(conversation_id)

    profile = await entity_memory.get_profile(customer.id)
    team_notes = await notas_del_equipo.para_prompt(get_current_tenant_id(), customer.id)
    rag = spec.memory.rag
    recalled = await vector_memory.recall(
        latest_message,
        customer_id=customer.id,
        conversation_id=conversation_id,
        top_k=rag.topK if rag else 3,
        # `minScore` es similitud (1.0 = idéntico); `recall` usa distancia coseno,
        # así que se invierte (ADR-0050).
        max_distance=(1.0 - rag.minScore) if rag else 0.6,
    )

    from core.plugin_manager import plugin_manager

    available_skills = mcp_host.list_skills()
    # Enablement por tenant (ADR-0019): solo skills de los packs del AgentSpec.
    enabled = enabled_packs(spec)
    # Salud por tenant (ADR-0024): un plugin roto para ESTE tenant (por un
    # PluginError de runtime) no debe ofrecerse, aunque siga registrado en
    # mcp_host para los demás tenants. OJO: `enabled` (arriba) se reusa más
    # abajo para filtrar guardrails -- ese filtro NO debe tocarse acá, los
    # guardrails de un plugin con salud rota siguen corriendo a propósito.
    disabled_for_tenant = await plugin_manager.disabled_plugins_for_tenant(get_current_tenant_id())
    available_skills = [
        s for s in available_skills if s.plugin_id in enabled and s.plugin_id not in disabled_for_tenant
    ]
    # Candidatas: TODAS las tools de los packs habilitados (sin router por turno)
    # más las declarativas del tenant (ADR-0052). El flujo (ADR-0054) decide el
    # subconjunto y el orden; sin flujo, se cae al router por keywords de siempre.
    candidate_tools = mcp_host.get_skill_tools([s.name for s in available_skills])
    from core.mcp.declarative import tools_for_spec

    candidate_tools = [*candidate_tools, *tools_for_spec(spec)]
    candidate_tools = [t for t in candidate_tools if _en_esta_superficie(t)]

    # Prerequisito operativo (ADR-0072): una tool que necesita una conexión activa
    # (p. ej. google_calendar) no se ofrece si el tenant no la tiene conectada. Se
    # aplica ACÁ y en `_tool_denial` (revocación a mitad de turno).
    from core.gateway.connections import active_connection_type_ids

    connected_types = await active_connection_type_ids(get_current_tenant_id())
    candidate_tools = [t for t in candidate_tools if await _connections_ok(t, connected_types)]

    no_disponible = ""
    sueltas: tuple[str, ...] = ()  # herramientas de etapas que la superficie quita del texto
    if compilado is None:
        spec = spec.en_superficie(superficie.reglas())
        flow = await resolve_flow(spec, available={t.name for t in candidate_tools})
        if flow is not None:
            flow, sueltas = flujo_en_superficie(flow, superficie.reglas())
    elif compilado.flujo is None:
        flow = None
    else:
        # El flujo fijo es el de la release completa; lo que falta en este turno (salud, conexión o
        # desactivado) va como aviso al bloque dinámico, calculado antes del motor (HU-AOS-35).
        disponibles = {t.name for t in candidate_tools}
        sueltas = compilado.sueltas
        if any(nombre in disponibles for nombre in (*compilado.flujo.tool_names, *sueltas)):
            flow = copy.deepcopy(compilado.flujo)  # lo compilado es de todos los turnos de la release
            no_disponible = aviso_no_disponible(flow, disponibles, app_settings.language if app_settings else None)
        else:
            # Ninguna herramienta del flujo disponible: la rama de siempre (router por palabras y sin
            # bloque de flujo), con el armado de siempre: los bloques compilados traen el flujo.
            flow = None
            compilado = None
    if flow is not None:
        by_name = {t.name: t for t in candidate_tools}
        active_tools = [by_name[name] for name in dict.fromkeys((*flow.tool_names, *sueltas)) if name in by_name]
        # Las tools del core (memoria, perfil, escalamiento, correo, suscripciones)
        # se ofrecen aunque ninguna sección las nombre (HU-FWK-01, ADR-0109).
        en_flujo = {t.name for t in active_tools}
        active_tools += [t for t in candidate_tools if t.always_available and t.name not in en_flujo]
        flow_summary = render_flow(flow)
    else:
        selected_names = select_relevant_skills(latest_message, recent_context, available_skills)
        active_tools = mcp_host.get_skill_tools(selected_names)
        active_tools = [t for t in (*active_tools, *tools_for_spec(spec)) if _en_esta_superficie(t)]
        flow_summary = ""

    active_tools = [t for t in active_tools if await _connections_ok(t, connected_types)]
    active_tools = _solo_las_concedidas(spec, active_tools)

    # Ids vigentes de la conversación (ADR-0130): el historial es solo texto y el modelo
    # no ve el `quote_id` que devolvió una tool en un turno anterior.
    agente_del_turno = release_vigente.agente_del_turno()
    # Con varios agentes en la conexión, `enabled` trae las habilidades de todos: los guardrails y las referencias son
    # solo los de este agente (y los plugins propios del negocio). Las afirmaciones de cierre siguen siendo las de toda
    # la conexión: decir que algo quedó hecho exige la tool que lo hace, sea quien sea el agente.
    release_del_turno = release_vigente.vigente()
    del_negocio = release_del_turno.tenant_plugins if release_del_turno is not None else ()
    gobiernan = packs_que_gobiernan(
        enabled,
        agente_del_turno.packs if agente_del_turno is not None else None,
        [*(pack_de_la_tool(t.name, t.plugin_id) for t in active_tools), *del_negocio],
    )
    referencias = await cargar_referencias(gobiernan, disabled_for_tenant, conversation_id, customer.id)
    # Ficha de lo que cada módulo habilitado ya sabe del cliente (HU-CRM-14): acotada y tolerante a fallos.
    # Apagada por defecto: solo la trae el agente que encendió sus herramientas de datos del cliente.
    packs_del_agente = (
        set(agente_del_turno.packs)
        if agente_del_turno is not None and agente_del_turno.packs is not None
        else enabled
    )
    relacion = (
        await relacion_con_modulos.para_prompt(customer.id, packs_del_agente)
        if await datos_del_cliente_activos(agente_del_turno.agent_id if agente_del_turno is not None else None)
        else ""
    )
    # Motor de procedimientos (HU-AOS-05), en todo negocio (ADR-0191): trae la tarjeta de estado
    # (ADR-0114) y, con tarea en foco, las acciones de su etapa.
    motor = await contexto_del_motor(
        conversation_id, customer_id=customer.id, channel=conversation.channel, enabled=enabled,
        disabled=disabled_for_tenant, herramientas_base=active_tools, candidatas=candidate_tools,
        texto_cliente=latest_message, confirmar_tambien=frozenset(confirmed_actions_v2(spec)),
        en_prueba=is_panel_test(conversation),
        concedidas_por_otra=frozenset(t.name for t in active_tools if getattr(t, "concedida_por", "")),
    )
    if motor is not None:
        motor.ejecutor = _ejecutor_del_motor(conversation, customer, spec)
        motor.ejecutor_de_consulta = _ejecutor_de_consulta(conversation, customer)
        # Confirmaciones de datos al empezar el turno (adenda 2026-10-12 de ADR-0113).
        await motor.al_empezar_turno()
        active_tools = motor.herramientas()
    # Tarea en foco al empezar el turno → `core_decisions.focus_task_id` (HU-AOS-15), antes de decidir.
    anotar_foco(motor.foco_task_id if motor is not None else None)
    state_card = motor.tarjeta if motor is not None else ""

    # Segunda adenda 2026-12-22 de ADR-0050: sin tarea en foco, el servidor pregunta por la acción cuando el cliente elige
    # y la llama cuando contesta «sí», sin depender de cómo lo redacte el modelo. Va antes del prompt: con la acción ya
    # aceptada (o el pendiente descartado) el prompt no puede pedirle al modelo que la repita.
    libre = motor is None or not motor.en_foco
    contexto_pregunta = _contexto_de_la_pregunta(conversation, customer)
    confirmada = (
        await pregunta_del_sistema.aceptada(conversation.tenant_id, active_tools, contexto_pregunta) if libre else None
    )

    prompt_ctx = PromptContext(
        assistant_name=app_settings.assistant_name if app_settings else settings.app_name,
        business_description=app_settings.business_description if app_settings else "",
        language=app_settings.language if app_settings else "es",
        tone=spec.persona.tone,
        warmth=spec.persona.warmth,
        emojis=spec.persona.emojis,
        max_length=spec.persona.maxLength,
        brand_voice=app_settings.brand_voice if app_settings else "",
        flow_summary=flow_summary,
        active_skills_summary=skills_summary(active_tools),
        recalled_memories=recalled,
        entity_profile=entity_memory.profile_to_prompt(profile),
        relacion=relacion,
        referencias=referencias,
        accion_por_confirmar="" if confirmada is not None else await _accion_por_confirmar(conversation, active_tools),
        state_card=state_card,
        team_notes=team_notes,
        # HU-AOS-82: el horario propio del agente en foco, si tiene; si no, el del negocio.
        service_hours=horario_de_servicio.para_prompt(
            con_horario_del_agente(
                app_settings.escalation_config if app_settings else None,
                agente_del_turno.schedule if agente_del_turno is not None else None,
            ),
            app_settings.language if app_settings else None,
        ),
        # Zona del negocio para la fecha y hora actual del prompt (ADR-0091).
        timezone=(getattr(app_settings, "timezone", None) if app_settings else None) or DEFAULT_TIMEZONE,
    )
    # Con release, los campos de AppSettings congelados en ella (ADR-0117 §2).
    prompt_ctx = con_valores_de_release(prompt_ctx)
    if no_disponible:
        prompt_ctx = dataclasses.replace(prompt_ctx, no_disponible=no_disponible)
    if compilado is not None:
        # Prefijo idéntico byte a byte en todos los turnos de la versión (caché del proveedor).
        system_blocks = [*compilado.bloques_fijos, bloque_dinamico(prompt_ctx)]
    else:
        system_blocks = await build_system_blocks(spec, prompt_ctx)

    # ---------------- 2. Proveedor y routing
    # `behavior` se adelanta acá (antes vivía después del routing) porque
    # ahora también resuelve los umbrales del difficulty router por tenant
    # -- se reusa el mismo dict más abajo para guardrail_max_retries/
    # disabled_guardrails, sin recalcularlo dos veces.
    behavior = dict(app_settings.behavior_config) if app_settings else {}
    # Clamps (no solo en el form del admin, auditor-multitenant 2026-09-12):
    # behavior_config es JSONB libre, puede llegar por otra vía (script,
    # migración, endpoint futuro) sin pasar por la validación del form --
    # incluido un `None` explícito guardado (una key presente pero vacía,
    # distinta de "sin configurar"), que `_clamped_int` trata igual que si
    # faltara del todo.
    # Los rangos viven en `core/config_limites.py` (SPEC-37, HU-CFG-03): un solo sitio para la API,
    # el panel SSR y este recorte, que además tolera valores no numéricos.
    def _clamped_int(key: str, default: int) -> int:
        return leer_entero(behavior, key, default)

    difficulty_long_message_threshold = _clamped_int(
        "difficulty_long_message_threshold", LONG_MESSAGE_THRESHOLD
    )
    difficulty_turnos_sin_resolver_threshold = _clamped_int(
        "difficulty_turnos_sin_resolver_threshold", TURNOS_SIN_RESOLVER_THRESHOLD
    )
    difficulty_score_threshold = _clamped_int(
        "difficulty_score_threshold", DIFFICULTY_SCORE_THRESHOLD
    )

    turnos_sin_resolver = int(conversation.state.get("turnos_sin_resolver", 0))
    # Techo del nivel de IA según el plan (ADR-0210 §4): ningún modelo del turno sube por encima del nivel que el
    # plan incluye. None con llave propia o sin plan. No toca el spec (cacheado por versión) ni su hash.
    techo_ia = await _techo_del_turno(app_settings)
    routing = route_model(
        message=latest_message,
        turnos_sin_resolver=turnos_sin_resolver,
        default_model=_resolved_model(app_settings, spec, settings.llm_model, techo=techo_ia),
        # v2.0.0 (ADR-0050): el modelo de razonamiento es por tenant
        # (`spec.model.router`); cae al global del .env si no está seteado.
        reasoning_model=recortar(spec.model.router or settings.llm_model_reasoning, techo_ia, "router"),
        routing_enabled=settings.difficulty_routing,
        requires_tools=bool(active_tools),
        long_message_threshold=difficulty_long_message_threshold,
        turnos_sin_resolver_threshold=difficulty_turnos_sin_resolver_threshold,
        score_threshold=difficulty_score_threshold,
    )
    provider = _resolved_provider(
        app_settings, routing.model, thinking=routing.reason == "complex_signals"
    )
    # Política de modelo por riesgo (HU-AOS-09): None salvo con el motor activo.
    politica = _politica_del_turno(motor, app_settings, spec, routing, techo=techo_ia)
    if politica is not None:
        provider = politica.envolver(provider)
    tool_schemas = to_llm_schemas(active_tools) if routing.allow_tools else None
    # v2.0.0 (ADR-0050): temperatura del tenant (clampeada -- el raw_json de
    # /admin/spec puede traer cualquier float).
    temperature = max(0.0, min(2.0, spec.model.temperature))

    # Reintentos de guardrail antes de escalar de verdad (pedido explícito del
    # usuario: "intentos fallidos" configurable por tenant, mismo patrón exacto
    # que debounce_mode -- JSONB libre en AppSettings, sin tocar el contrato
    # AgentSpec congelado). Fallback al default global si el tenant no lo seteó.
    # `_clamped_int` (no solo `.get(key, default)`): hallazgo de
    # `auditor-multitenant` sobre el diff de los umbrales de dificultad --
    # un `None` explícito en `behavior_config` para esta key tumbaría el
    # turno con `TypeError` sin este mismo cuidado.
    guardrail_max_retries = _clamped_int("guardrail_max_retries", MAX_GUARDRAIL_RETRIES)
    # Qué hacer al agotar los reintentos (ADR-0092): solo "neutral" cambia el
    # comportamiento; cualquier otro valor (o ninguno) escala como siempre.
    guardrail_fail_action = "neutral" if behavior.get("guardrail_fail_action") == "neutral" else "escalate"
    # Guardrail individual on/off por tenant (mismo patrón, ver `AppSettings.
    # behavior_config`): apagar un guardrail puntual (ej. `crm_amount_check`)
    # sin apagar el pack entero. Incluye los interruptores del verificador
    # (`verificador_*`, con los nombres viejos de commerce ya traducidos): esos no los apaga el negocio
    # (HU-CFG-14), así que se descartan aunque una fila antigua los traiga.
    disabled_guardrails = desactivados_del_negocio(behavior.get("disabled_guardrails", []))

    # ---------------- 3. Agentic loop
    messages = list(history)
    # _load_history puede devolver turnos cacheados en working memory (Redis)
    # que no incluyen el mensaje que acaba de llegar (append_turn solo escribe
    # ahí al FINAL del turno, en _finish_turn) — sin esto el LLM respondería
    # sin ver el mensaje actual del cliente en cualquier turno posterior al
    # primero de la conversación.
    if not messages or messages[-1].role != "user" or messages[-1].content != latest_message:
        messages.append(LLMMessage(role="user", content=latest_message))
    # Invariante 7: lo que escribió el cliente no puede hacerse pasar por un `[SISTEMA] …` interno. Los del loop
    # se agregan después de esto.
    messages = desactivar_marca_en_mensajes_del_cliente(messages)
    # El bloque dinámico viaja justo antes del mensaje del cliente de este turno, detrás del
    # historial (adenda 2026-11-27 de ADR-0117): el historial anterior entra al prefijo cacheado.
    # El ancla no se mueve en el turno: las vueltas con tools y los reintentos se agregan al final.
    ancla_del_turno = len(messages) - 1
    system_blocks = [*system_blocks[:-1], BloqueDelTurno(system_blocks[-1], ancla_del_turno)]
    all_tool_results: list[dict[str, Any]] = []
    # Un comando del hilo aplicado (HU-AOS-06) resuelve el turno aunque no sea una acción.
    hubo_comando_ok = False
    # La acción espera el sí del cliente (HU-ARCH-36): ni resuelve el turno ni suma como estancado.
    hubo_confirmacion_pedida = False
    # (acción, argumentos, resultado) de la llamada que hizo el sistema en este turno.
    ya_hecha: tuple[str, dict[str, Any], dict[str, Any]] | None = None
    guardrail_retries = 0
    # Borrador que ya pasó todo salvo el largo (`persona.maxLength`, adenda de ADR-0050):
    # si el texto de su único reintento falla una verificación dura, se entrega este.
    largo_guardado: tuple[str, Any] | None = None
    entrega_guardada = False
    # Respuesta que el modelo iba a dar sin guardar los datos del cliente (adenda 2026-12-29 de ADR-0113): se le avisa una
    # sola vez por turno, y si tampoco guarda, o el proveedor falla después, sale esta misma.
    sin_guardar: Any = None
    aviso_de_guardar_dado = False
    en_el_aviso = False  # la vuelta en curso es la que contesta el aviso
    # Preguntó por una acción sin llamarla (adenda 2027-01-01 de ADR-0050): desde el aviso, las llamadas solo abren el
    # pendiente. La pregunta la vuelve a escribir el modelo con lo que llamó: la de antes podía hablar de otros datos.
    solo_abrir = False
    por_resumen_propio = False  # el aviso fue por copiar el resumen del sistema (adenda 2027-01-01 de ADR-0113)
    # Verificador de afirmaciones (ADR-0119, HU-ARCH-29). Las URLs que el negocio o
    # el cliente ya pusieron en la conversación son evidencia; las del asistente no.
    # El último bloque del prompt es el dinámico (perfil del cliente, memorias y
    # fecha, `build_system_blocks`): lo escribe en parte el propio asistente
    # (`remember_fact`, memorias de turnos previos), así que no cuenta.
    contexto_sistema = "\n".join(system_blocks[:-1])
    del_cliente = [m.content for m in messages if m.role == "user" and isinstance(m.content, str)]
    contexto_urls = "\n".join([contexto_sistema, *del_cliente])
    # Para el eco de horarios (HU-AOS-20) solo cuenta el último mensaje del cliente.
    contexto_cliente = del_cliente[-1] if del_cliente else ""
    afirmaciones = None
    motivos_verificador: list[str] = []
    veredicto = None
    turn_cost: float = 0.0
    budget = spec.policies.budgetUsdPerConversation
    usage = _TurnUsage()
    usage.politica = politica.uso if politica is not None else None
    usage.key_mode = "byok" if _usa_llave_propia(app_settings) else "platform"

    # Span del turno (OTel): atributos para el panel/trazas.
    tracer = get_tracer()
    turn_span = tracer.start_span("turn")
    costo.conversation_id, costo.spec, costo.usage, costo.span = conversation_id, spec, usage, turn_span
    span_attributes(
        turn_span,
        tenant_id=str(get_current_tenant_id()),
        conversation_id=str(conversation_id),
        agent_spec_version=spec.version,
    )

    # El cliente eligió algo de lo ofrecido: el servidor pregunta por la acción, sin el modelo.
    if libre and confirmada is None:
        pregunta = await pregunta_del_sistema.elegida(conversation.tenant_id, active_tools, contexto_pregunta)
        if pregunta is not None:
            await enrutar(conversation)
            return await _close_turn(
                conversation_id, spec, app_settings, usage, turn_span, latest_message, pregunta,
                resolved=True, image_url=None,
            )

    max_iterations = max(1, min(50, spec.policies.maxToolCallsPerTurn))
    # Con el motor activo, una vuelta que solo llevó comandos del hilo no gasta el tope, hasta
    # `VUELTAS_LIBRES_DE_COMANDOS` (adenda 2026-10-13 de ADR-0113).
    tope = max_iterations
    techo = min(50, max_iterations + VUELTAS_LIBRES_DE_COMANDOS)
    _iteration = -1
    while (_iteration := _iteration + 1) < tope:
        # Presupuesto (ADR-0015): se mide ANTES de llamar al LLM, en la cabecera.
        if budget is not None:
            spent = await conversation_spent(conversation_id) + turn_cost
            if spent >= budget:
                await bloquear(conversation, "budget")  # sin efecto si el turno ya se enrutó
                await _mark_budget_exhausted(conversation_id)
                closure = con_avisos_obligatorios(await load_response(spec, "budget_exhausted") or "", all_tool_results)
                await _write_usage_ledger(conversation_id, spec, usage, turn_span)
                return TurnResult(text=closure) if closure else None
        await enrutar(conversation)  # la decisión del turno, una vez, antes del primer LLM
        try:
            si_de = confirmada.mensaje_id if confirmada is not None else None
            if confirmada is not None:
                # El cliente ya aceptó: la primera vuelta es esa llamada, con lo que se le preguntó. Pasa por la misma
                # compuerta que las del modelo, que después escribe el cierre con el resultado.
                response = _llamada_aceptada(confirmada)
                confirmada = None
                tope += 1  # esta vuelta no gasta el tope del modelo
            else:
                with tracer.start_as_current_span("llm_call") as llm_span:
                    async with asyncio.timeout(_TIMEOUT_DEL_AVISO_S if en_el_aviso else None):
                        response = await provider.generate(
                            system_blocks=system_blocks,
                            messages=messages,
                            tools=tool_schemas,
                            max_tokens=settings.llm_max_tokens,
                            temperature=temperature,
                        )
                    span_attributes(
                        llm_span,
                        model=response.model,
                        tokens_in=response.usage.input_tokens,
                        tokens_out=response.usage.output_tokens,
                        cost_usd=_response_cost(provider, response),
                    )
        except (LLMProviderError, TimeoutError, ValueError) as exc:
            if not en_el_aviso and not isinstance(exc, LLMProviderError):
                raise
            # v2.0.0 (ADR-0050): fallback real. Si el proveedor/modelo primario
            # falla y el tenant definió `spec.model.fallback` (distinto), se
            # intenta UNA vez con ese modelo antes de escalar.
            metricas_negocio.llm_fallo(routing.model)
            fallback_model = recortar(spec.model.fallback, techo_ia) if spec.model.fallback else spec.model.fallback
            recovered = None
            if en_el_aviso:
                recovered = sin_guardar  # ya hay una respuesta: no se gasta otra llamada
            elif fallback_model and fallback_model != routing.model:
                try:
                    fallback_provider = _resolved_provider_fallback(app_settings, fallback_model)
                    recovered = await fallback_provider.generate(
                        system_blocks=system_blocks,
                        messages=messages,
                        tools=tool_schemas,
                        max_tokens=settings.llm_max_tokens,
                        temperature=temperature,
                    )
                    provider = fallback_provider
                    log.warning(
                        "llm_call_fallback_ok",
                        conversation_id=str(conversation_id),
                        fallback=fallback_model,
                    )
                except LLMProviderError:
                    metricas_negocio.llm_fallo(fallback_model)
                    log.exception("llm_call_fallback_failed", conversation_id=str(conversation_id))
            if recovered is None and sin_guardar is not None and not all_tool_results and not hubo_confirmacion_pedida:
                recovered = sin_guardar  # solo hubo comandos del hilo: la respuesta de antes del aviso sigue valiendo
            if recovered is not None and recovered is sin_guardar:
                log.warning("aviso_sin_guardar_recuperado", conversation_id=str(conversation_id), error=type(exc).__name__)
            if recovered is None:
                log.exception("llm_call_failed", conversation_id=str(conversation_id))
                await escalate(conversation_id, reason="llm_error", summary="Fallo del proveedor LLM")
                usage.escalated = True
                await _write_usage_ledger(conversation_id, spec, usage, turn_span)
                fallback_text = await load_response(spec, "fallback") or FALLBACK_REPLY
                fallback_text = con_avisos_obligatorios(fallback_text, all_tool_results)
                return TurnResult(text=fallback_text, escalated=True, simulado=consumir_simulado())
            response = recovered

        if response.model != MODELO_DEL_SISTEMA and response is not sin_guardar:
            turn_cost += _response_cost(provider, response)
            usage.add(provider, response)

        if en_el_aviso:
            en_el_aviso = False
            if por_resumen_propio and response.stop_reason == "end_turn" and response.content.strip() and not imita_resumen(
                response.content
            ):
                del messages[-2:]  # respondió sin el resumen: sale esta respuesta, y la copia ya no se recupera
                sin_guardar = response
            elif response.stop_reason != "tool_use":
                log.info("aviso_sin_guardar_sin_efecto", conversation_id=str(conversation_id), motivo=response.stop_reason,
                         por_resumen=por_resumen_propio, por_accion=solo_abrir)
                response = sin_guardar
                del messages[-2:]

        # ---- tool_use
        if response.stop_reason == "tool_use":
            messages.append(
                LLMMessage(
                    role="assistant", content=response.content, tool_calls=response.tool_calls,
                    # DeepSeek con thinking lo exige en la vuelta siguiente (HU-AOS-09).
                    reasoning_content=getattr(response, "reasoning_content", "") if politica is not None else "",
                )
            )
            for tool_call in response.tool_calls:
                with tracer.start_as_current_span("tool_execute") as tool_span:
                    if ya_hecha is not None and (tool_call.name, tool_call.arguments) == ya_hecha[:2]:
                        # El modelo repite lo que el sistema acaba de ejecutar con ese «sí»: recibe el mismo resultado.
                        result = dict(ya_hecha[2])
                    else:
                        result = await _execute_tool_safely(
                            conversation, customer, tool_call, spec, motor=motor, si_de=si_de, solo_abrir=solo_abrir
                        )
                    if si_de is not None and result.get("status") != STATUS_CONFIRMACION_REQUERIDA:
                        ya_hecha = (tool_call.name, dict(tool_call.arguments), result)
                    span_attributes(tool_span, tool=tool_call.name)
                # _tool_name (reservada, safe_renderer.py): guardrails como
                # crm_completion_check necesitan saber QUÉ tool produjo cada
                # resultado para verificar que una afirmación de "ya lo hice"
                # en el texto corresponda a una tool REALMENTE llamada, no solo
                # a que algún resultado exista.
                # _current_turn/_ok (HU-COM-02): distinguish el turno actual y el
                # éxito; un `crear_pedido` fallido o de un turno anterior no
                # respalda "tu pedido quedó confirmado".
                if motor is not None and motor.es_comando(tool_call.name):
                    # Un comando no es evidencia (su tarjeta trae datos que escribió el modelo): el
                    # estado entra al verificador por `_estado_del_verificador` (HU-AOS-06).
                    hubo_comando_ok = hubo_comando_ok or result.get("ok") is True
                elif isinstance(result, dict) and result.get("status") == STATUS_CONFIRMACION_REQUERIDA:
                    # No ocurrió: no es evidencia para el verificador ni para los guardrails de cierre.
                    hubo_confirmacion_pedida = True
                else:
                    all_tool_results.append(
                        {
                            **result,
                            TOOL_NAME_KEY: tool_call.name,
                            "_current_turn": True,
                            "_ok": not (isinstance(result, dict) and result.get("error")),
                        }
                    )
                usage.tool_calls.append({"tool": tool_call.name})
                messages.append(
                    LLMMessage(
                        role="tool",
                        tool_call_id=tool_call.id,
                        content=mcp_host.serialize_result(strip_reserved_keys(result)),
                    )
                )
                # Una tool (o un `BusinessError(escalate=True)`) pide relevo humano: p. ej. un
                # pedido por encima de `monto_alto_threshold` en pack_commerce. Se escala con el
                # mecanismo nativo y se corta el lote: con el bot pausado no corren más acciones.
                if isinstance(result, dict) and result.get("escalate") is True:
                    await escalate(
                        conversation_id,
                        reason=f"plugin:{tool_call.name}",
                        summary=str(result.get("error") or result.get("detail") or "")[:200],
                    )
                    usage.escalated = True
                    await _write_usage_ledger(conversation_id, spec, usage, turn_span)
                    escalation_text = await load_response(spec, "escalation") or ESCALATION_REPLY
                    escalation_text = con_avisos_obligatorios(escalation_text, all_tool_results)
                    return TurnResult(text=escalation_text, escalated=True, simulado=consumir_simulado())
            # La etapa cambió en el lote (HU-AOS-05): la vuelta siguiente ofrece sus acciones.
            if motor is not None and await motor.tras_lote():
                active_tools = motor.herramientas()
                tool_schemas = to_llm_schemas(active_tools) if routing.allow_tools else None
                # Adenda 2026-10-13: y ve la tarjeta y las capacidades vigentes (solo el bloque
                # dinámico, el último; el prefijo cacheado y `contexto_urls` no cambian).
                prompt_ctx = dataclasses.replace(
                    prompt_ctx, state_card=motor.tarjeta, active_skills_summary=skills_summary(active_tools)
                )
                system_blocks = [*system_blocks[:-1], BloqueDelTurno(bloque_dinamico(prompt_ctx), ancla_del_turno)]
                # Adenda 2026-12-27: si la etapa la cambió una ACCIÓN, su resultado también lleva la tarjeta, como el de un
                # comando. Sin eso, la última que queda en el hilo es la de `iniciar_procedimiento` («no le pidas datos»).
                if messages[-1].role == "tool" and not motor.es_comando(response.tool_calls[-1].name):
                    messages[-1] = dataclasses.replace(
                        messages[-1], content=_con_tarjeta(messages[-1].content, motor.tarjeta_para_la_accion)
                    )
            # Adenda 2026-12-28 (b) de ADR-0113: una consulta del primer paso sin el recorrido abierto. El último resultado
            # es lo más cercano que lee el modelo antes de responder.
            elif motor is not None and messages[-1].role == "tool":
                messages[-1] = dataclasses.replace(
                    messages[-1],
                    content=_con_aviso(messages[-1].content, motor.aviso_sin_abrir(response.tool_calls[-1].name)),
                )
            # Adenda 2026-12-28 (c): guardó un dato que puede traer adentro otro que falta (la ciudad en la dirección).
            # Adenda 2027-01-01 (b): o va a pedir lo que el cliente ya dio en el pedido anterior de esta conversación.
            if motor is not None and messages[-1].role == "tool":
                aviso = await motor.aviso_dentro_de_otro() or await motor.aviso_de_datos_anteriores()
                messages[-1] = dataclasses.replace(messages[-1], content=_con_aviso(messages[-1].content, aviso))
            if motor is not None and tope < techo and all(
                motor.es_comando(tc.name) for tc in response.tool_calls
            ):
                tope += 1
            continue

        # ---- refusal
        if response.stop_reason == "refusal":
            await escalate(conversation_id, reason="llm_refusal", summary=latest_message[:200])
            usage.escalated = True
            await _write_usage_ledger(conversation_id, spec, usage, turn_span)
            escalation_text = await load_response(spec, "escalation") or ESCALATION_REPLY
            escalation_text = con_avisos_obligatorios(escalation_text, all_tool_results)
            return TurnResult(text=escalation_text, escalated=True, simulado=consumir_simulado())

        # ---- copió el resumen del sistema sin un recorrido abierto (adenda 2027-01-01 de ADR-0113), o respondió sin guardar
        # los datos que dio el cliente (adenda 2026-12-29), o preguntó por una acción sin llamarla (adenda 2027-01-01 de
        # ADR-0050). Un solo aviso por turno.
        aviso = (
            motor.aviso_de_resumen_propio(response.content)
            # Con otra vuelta libre además de la del aviso: sin ella, una consulta más agotaría el tope y escalaría.
            if motor is not None and sin_guardar is None and not hubo_confirmacion_pedida and _iteration + 1 < tope
            else ""
        )
        es_resumen_propio = bool(aviso)
        sin_llamar = (
            confirmacion_pendiente.accion_sin_llamar(
                response.content, active_tools, {str(t["tool"]) for t in usage.tool_calls}
            )
            # Con lugar para consultar, llamar y responder.
            if libre and not aviso and sin_guardar is None and not hubo_confirmacion_pedida and largo_guardado is None
            and _iteration + 2 < tope
            else ""
        )
        if sin_llamar:
            aviso = confirmacion_pendiente.aviso_sin_llamar(sin_llamar)
        if (
            motor is not None
            and (aviso or not (aviso_de_guardar_dado or usage.tool_calls))
            and max_iterations > 1
            # Con lugar para la vuelta del aviso y la que responde después de guardar (cuestan como la que ya corrió).
            and (budget is None or await conversation_spent(conversation_id) + 3 * turn_cost < budget)
        ):
            por_resumen_propio = es_resumen_propio
            aviso_de_guardar_dado = True
            if aviso := aviso or await motor.aviso_sin_guardar():
                sin_guardar, en_el_aviso = response, True
                if sin_llamar:
                    solo_abrir = True
                    log.info("aviso_de_accion_sin_llamar", conversation_id=str(conversation_id), tool=sin_llamar)
                elif por_resumen_propio:
                    log.info("aviso_de_resumen_propio", conversation_id=str(conversation_id))
                tope, techo = tope + 1, techo + 1  # la vuelta del aviso no gasta el tope ni las libres de comandos
                messages.append(LLMMessage(role="assistant", content=response.content))
                messages.append(LLMMessage(role="user", content=f"[SISTEMA] {aviso}"))
                continue

        # ---- end_turn: guardrails
        # Se siembra con tool_results de turnos ANTERIORES (audit_log) + los del
        # turno actual -- sin esto, la verificación de montos solo veía
        # lo llamado en ESTE turno y escalaba conversaciones válidas cada vez que
        # el asistente repetía/confirmaba un monto ya verificado antes (mismo bug
        # que agent-sale ya había encontrado y resuelto en priceGuardrail.ts).
        # OJO: no se mezcla con `all_tool_results` (ese sigue siendo solo del
        # turno actual) porque ese sí alimenta `extract_safe_extras` más abajo --
        # si se mezclara ahí, un _safe_append viejo (ej. un link de pago vencido)
        # podría reaparecer en la respuesta de un turno nuevo sin relación.
        # v2.0.0 (ADR-0050): `forbiddenPhrases` del spec, ANTES de los guardrails de
        # packs, con el mismo mecanismo de reintento correctivo -> escalar. El largo
        # (`maxLength`) es un tope blando y se mira al final, cuando todo lo demás pasó.
        persona_verdict = _persona_frase_prohibida(response.content, spec)
        # Se verifica el texto como llegará al cliente: `strip_markdown` puede rearmar
        # una URL partida con asteriscos (`**https**://…`).
        borrador = strip_markdown(response.content)
        if persona_verdict is not None:
            verdict = persona_verdict
        else:
            # Verificador (ADR-0119): quita links sin respaldo y comprueba montos y
            # afirmaciones de cierre contra la evidencia. Corre antes que los
            # guardrails de packs, que ven el texto ya corregido.
            if afirmaciones is None:
                afirmaciones = await cargar_afirmaciones(enabled)
                # HU-AOS-07: con el motor activo, también las `claims` compiladas de los
                # procedimientos disponibles (con la bandera apagada, ninguna).
                if motor is not None:
                    afirmaciones = [*afirmaciones, *motor.afirmaciones()]
            veredicto = verificar_seguro(
                borrador,
                [*history_tool_results, *all_tool_results],
                contexto_urls,
                afirmaciones,
                disabled_guardrails,
                estado=await _estado_del_verificador(motor, referencias),
                # HU-AOS-20 parte 3: horarios y preguntas (solo con el estado del motor activo).
                contexto_sistema=contexto_sistema,
                contexto_cliente=contexto_cliente,
                zona=prompt_ctx.timezone,
                modos=_modos_del_verificador(motor),
            )
            borrador = veredicto.texto
            if not veredicto.passed:
                motivos_verificador.append(veredicto.motivo)
                verdict = GuardrailResult(
                    passed=False,
                    reason=veredicto.codigo,
                    retry_instruction=await instruccion_correctiva(spec, veredicto),
                )
            else:
                # Reglas del agente (ADR-0051), tipadas en `AgentSpecV3.guardrails` (ADR-0206 §1).
                custom_rules = spec.guardrails or None
                verdict = await run_guardrails(
                    borrador,
                    [*history_tool_results, *all_tool_results],
                    gobiernan,
                    disabled_guardrails,
                    custom_rules=custom_rules,
                )
        if not verdict.passed and largo_guardado is not None:
            # El texto del reintento de largo falló una verificación dura: se entrega el
            # borrador largo, que ya la había pasado. El reintento de largo nunca empeora
            # el resultado ni gasta reintentos de veracidad (adenda de ADR-0050).
            log.warning(
                "persona_largo_reintento_descartado",
                conversation_id=str(conversation_id),
                guardrail=verdict.reason.split(":", 1)[0][:120],
            )
            borrador, veredicto = largo_guardado
            entrega_guardada = True
        elif not verdict.passed:
            if guardrail_retries < guardrail_max_retries and not _regla_que_escala(verdict, spec):
                guardrail_retries += 1
                if politica is not None and persona_verdict is None and veredicto is not None and not veredicto.passed:
                    politica.reintento_del_verificador()  # el reintento usa el respaldo (HU-AOS-09)
                messages.append(LLMMessage(role="assistant", content=response.content))
                messages.append(LLMMessage(role="user", content=f"[SISTEMA] {verdict.retry_instruction}"))
                continue
            # `verdict.reason` puede traer fragmentos de la respuesta del LLM
            # (montos, datos del cliente): se persiste solo el identificador del
            # guardrail, no el texto completo (evita PII en `escalations.summary`).
            guardrail_id = verdict.reason.split(":", 1)[0][:120]
            if veredicto is not None and motivos_verificador:
                await registrar_veredicto(
                    conversation_id,
                    veredicto,
                    resultado="fallo",
                    intentos=guardrail_retries + 1,
                    motivos=motivos_verificador,
                )
            if guardrail_fail_action == "neutral":
                marcar_neutral()
                # ADR-0092: no escala ni pausa el bot. Responde que va a
                # verificar (más lo que el servidor ya confirmó en el turno),
                # deja rastro y cuenta el turno como NO resuelto: el
                # autoescalado por turnos sin resolver sigue siendo la red.
                await record_audit(
                    actor="core:guardrail",
                    action="guardrail_neutral",
                    conversation_id=conversation_id,
                    input_data={"guardrail": guardrail_id},
                )
                extras = extract_safe_extras(all_tool_results)
                verifying = await load_response(spec, "verifying") or VERIFYING_REPLY
                return await _close_turn(
                    conversation_id,
                    spec,
                    app_settings,
                    usage,
                    turn_span,
                    latest_message,
                    apply_safe_extras(verifying, extras),
                    resolved=False,
                    image_url=extras.image_url,
                )
            # Rastro del motivo también en el canal `test` (donde `escalate` no deja fila): solo el
            # identificador del guardrail y la etiqueta de la afirmación, sin texto del borrador.
            await record_audit(
                actor="core:guardrail",
                action="guardrail_escalated",
                conversation_id=conversation_id,
                input_data={"guardrail": guardrail_id, "afirmacion": _etiqueta_del_bloqueo(verdict.reason, veredicto)},
            )
            await escalate(conversation_id, reason="guardrail", summary=guardrail_id)
            usage.escalated = True
            await _write_usage_ledger(conversation_id, spec, usage, turn_span)
            escalation_text = await load_response(spec, "escalation") or ESCALATION_REPLY
            escalation_text = con_avisos_obligatorios(escalation_text, all_tool_results)
            return TurnResult(text=escalation_text, escalated=True, simulado=consumir_simulado())
        elif (
            largo_guardado is None
            and _persona_excede_largo(borrador, spec)
            # Sin una vuelta libre, el reintento terminaría en `max_iterations` y
            # escalaría; sin presupuesto, en el cierre por presupuesto.
            and _iteration + 1 < tope
            and (budget is None or await conversation_spent(conversation_id) + turn_cost < budget)
        ):
            # Tope blando (adenda de ADR-0050): un solo reintento propio, que no toca
            # `guardrail_retries` ni `guardrail_fail_action`. El borrador ya verificado
            # queda guardado por si el texto del reintento sale peor.
            largo_guardado = (borrador, veredicto)
            messages.append(LLMMessage(role="assistant", content=response.content))
            messages.append(LLMMessage(role="user", content=f"[SISTEMA] {await _instruccion_largo(spec)}"))
            continue

        # ---- respuesta final
        intentos = guardrail_retries + (2 if largo_guardado is not None else 1)
        if veredicto is not None and (veredicto.extrajo_algo or motivos_verificador or veredicto.error):
            await registrar_veredicto(
                conversation_id,
                veredicto,
                resultado="error" if veredicto.error else ("reintento" if motivos_verificador else "ok"),
                intentos=intentos,
                motivos=motivos_verificador,
            )
        if _persona_excede_largo(borrador, spec):
            if largo_guardado is None:
                entregado = "sin_reintento"
            else:
                entregado = "guardado" if entrega_guardada else "reintento"
            await _registrar_largo_excedido(conversation_id, spec, len(borrador), entregado)
        extras = extract_safe_extras(all_tool_results)
        # Adenda 2026-10-13: con el motor activo, un append cuyo link el texto ya trae no se repite.
        final_text = apply_safe_extras(borrador, extras, por_enlace=motor is not None)
        # HU-AOS-09: si el turno pidió una confirmación, el cliente confirma lo que armó el
        # servidor (args firmados y datos de la tarea), no el texto del modelo.
        confirmacion = (
            await motor.confirmacion_del_turno(
                hubo_acciones=bool(all_tool_results),
                # Una imagen o la confirmación de otra acción no caben en el mensaje del dato.
                respuesta="" if extras.image_url or hubo_confirmacion_pedida else final_text,
            )
            if motor is not None
            else None
        )
        pregunta = (
            await pregunta_del_sistema.redactada(conversation.tenant_id, active_tools, contexto_pregunta)
            if confirmacion is None and hubo_confirmacion_pedida and libre
            else None
        )
        del_modelo = final_text
        contesto_antes = confirmacion is not None and bool(confirmacion.antes)
        if confirmacion is not None:
            confirmacion = _con_avisos_delante(confirmacion, all_tool_results)
            final_text = confirmacion.texto
        elif pregunta is not None:
            final_text = apply_safe_extras(pregunta, extras, por_enlace=motor is not None)
        elif final_text.strip():
            # Aviso de tratamiento de datos (HU-CRM-16): la primera respuesta útil lo lleva, una vez por
            # versión. Lo anexa el sistema después de los guardrails; apagado por defecto.
            aviso_de_datos = await aviso_en_el_chat(
                get_current_tenant_id(), conversation, customer, app_settings.behavior_config if app_settings else None
            )
            if aviso_de_datos:
                final_text = f"{final_text.rstrip()}\n\n{aviso_de_datos}"
        resultado = await _close_turn(
            conversation_id,
            spec,
            app_settings,
            usage,
            turn_span,
            latest_message,
            final_text,
            resolved=bool(all_tool_results) or hubo_comando_ok,
            count_unresolved=not _turno_avanza_sin_tools(
                latest_message,
                # Cuenta lo que dijo el modelo, como siempre: la pregunta que agrega el kernel no hace avanzar.
                del_modelo if contesto_antes else final_text,
                bool(all_tool_results) or hubo_comando_ok or hubo_confirmacion_pedida,
            ),
            image_url=extras.image_url if confirmacion is None else None,
        )
        if confirmacion is not None and not resultado.escalated:
            resultado.confirmacion = confirmacion
        return resultado

    # Se agotaron las iteraciones. Con el motor activo y una tarea en foco, el kernel responde con
    # lo que falta en vez de escalar (adenda 2026-10-13 de ADR-0113); si no lo sabe, escala.
    salida = await motor.salida_al_agotar(hubo_acciones=bool(all_tool_results)) if motor is not None else None
    if salida is not None:
        texto_kernel, confirmacion = salida
        if veredicto is not None and motivos_verificador:
            # Las vueltas se fueron en reintentos del verificador: queda su rastro, como al escalar.
            await registrar_veredicto(
                conversation_id, veredicto, resultado="fallo", intentos=guardrail_retries + 1,
                motivos=motivos_verificador,
            )
        extras = extract_safe_extras(all_tool_results)
        if confirmacion is None:
            texto_kernel = apply_safe_extras(texto_kernel, extras, por_enlace=True)
        else:
            confirmacion = _con_avisos_delante(confirmacion, all_tool_results)
            texto_kernel = confirmacion.texto
        resultado = await _close_turn(
            conversation_id, spec, app_settings, usage, turn_span, latest_message, texto_kernel,
            resolved=bool(all_tool_results) or hubo_comando_ok,
            count_unresolved=not hubo_confirmacion_pedida,
            image_url=extras.image_url if confirmacion is None else None,
        )
        if confirmacion is not None and not resultado.escalated:
            resultado.confirmacion = confirmacion
        return resultado
    await escalate(conversation_id, reason="max_iterations", summary="Loop sin resolución")
    usage.escalated = True
    await _write_usage_ledger(conversation_id, spec, usage, turn_span)
    escalation_text = await load_response(spec, "escalation") or ESCALATION_REPLY
    escalation_text = con_avisos_obligatorios(escalation_text, all_tool_results)
    return TurnResult(text=escalation_text, escalated=True, simulado=consumir_simulado())


# ------------------------------------------------------------------ helpers
def _con_avisos_delante(confirmacion: Any, tool_results: list[dict[str, Any]]) -> Any:
    """La confirmación de otra acción reemplaza la respuesta: los avisos obligatorios del turno van antes, en `antes`."""
    antes = con_avisos_obligatorios(confirmacion.antes, tool_results)
    return confirmacion if antes == confirmacion.antes else dataclasses.replace(confirmacion, antes=antes)


def _con_tarjeta(resultado: str, tarjeta: str) -> str:
    """El resultado de una acción, ya serializado para el modelo, con la tarjeta de estado vigente. Solo cambia lo que lee
    el modelo: la evidencia del verificador y la auditoría guardan el resultado de la acción sin ella. Un resultado con
    error se queda como está: dice qué hacer (pedir la ciudad) y la tarjeta podría contradecirlo («no le pidas datos»)."""
    return _con_campo(resultado, "state_card", tarjeta)


def _con_aviso(resultado: str, aviso: str) -> str:
    """El resultado de una consulta con el aviso de abrir el recorrido. Mismas reglas que `_con_tarjeta`, y tampoco va si
    la acción espera la confirmación del cliente: serían dos indicaciones opuestas."""
    return _con_campo(resultado, "next_step", aviso, sin_status="confirmation_required")


def _con_campo(resultado: str, campo: str, valor: str, *, sin_status: str | None = None) -> str:
    if not valor:
        return resultado
    try:
        datos = json.loads(resultado)
    except ValueError:
        return resultado
    if not isinstance(datos, dict) or datos.get("error"):
        return resultado
    if sin_status is not None and datos.get("status") == sin_status:
        return resultado
    return json.dumps({**datos, campo: valor}, ensure_ascii=False, default=str)


def _persona_frase_prohibida(response_text: str, spec) -> GuardrailResult | None:  # type: ignore[no-untyped-def]
    """`forbiddenPhrases` del spec (ADR-0050): guardrail duro, comparte el reintento y
    `guardrail_fail_action` con el verificador. None si la respuesta pasa."""
    lowered = response_text.lower()
    for idx, phrase in enumerate(spec.persona.forbiddenPhrases):
        if phrase and phrase.lower() in lowered:
            # No se interpola la frase cruda en la instrucción (evita inyectar
            # contenido admin-controlado con prefijo [SISTEMA]): se referencia por
            # posición.
            return GuardrailResult(
                passed=False,
                reason="persona_forbidden_phrase",
                retry_instruction=(
                    "Tu respuesta usó una frase prohibida para este negocio "
                    f"(la #{idx + 1} de la lista). Reformulala sin frases prohibidas."
                ),
            )
    return None


def _persona_excede_largo(texto: str, spec) -> bool:  # type: ignore[no-untyped-def]
    """`persona.maxLength` (adenda de ADR-0050) es un tope blando: pedir que se acorte,
    nunca escalar. `0` lo apaga. Se mide el texto que escribió el modelo, sin los
    `_safe_append` del servidor."""
    return bool(spec.persona.maxLength) and len(texto) > spec.persona.maxLength


async def _instruccion_largo(spec) -> str:  # type: ignore[no-untyped-def]
    """Instrucción del reintento de largo: sección `persona_max_length` del playbook
    `respuestas` (invariante 3). `{max_length}` es un entero del spec."""
    texto = await load_response(spec, "persona_max_length") or INSTRUCCION_LARGO
    return texto.replace("{max_length}", str(spec.persona.maxLength))


async def _registrar_largo_excedido(
    conversation_id: uuid.UUID, spec, largo: int, entregado: str  # type: ignore[no-untyped-def]
) -> None:
    """Rastro de una respuesta entregada por encima de `persona.maxLength`, sin texto.
    `entregado`: `reintento` (el texto acortado seguía largo), `guardado` (el reintento
    falló una verificación y se entregó el borrador original) o `sin_reintento` (no
    quedaba vuelta ni presupuesto). Dato por turno: HU-AOS-10 lo mueve a
    `turn_outcomes` cambiando solo esta función, como `registrar_veredicto`."""
    log.warning(
        "persona_max_length_excedido",
        conversation_id=str(conversation_id),
        largo=largo,
        tope=spec.persona.maxLength,
        entregado=entregado,
    )
    await record_audit(
        actor="core:persona",
        action="persona_max_length_excedido",
        conversation_id=conversation_id,
        input_data={"largo": largo, "tope": spec.persona.maxLength, "entregado": entregado},
    )


def _regla_que_escala(verdict: GuardrailResult, spec: Any) -> bool:
    """ADR-0051: una regla del agente con `action: escalate` no gasta reintentos correctivos; va directo a la acción
    de falla del negocio (escalar o neutral). `run_guardrails` la reporta como `regla:<nombre>`."""
    if not verdict.reason.startswith("regla:"):
        return False
    nombre = verdict.reason.removeprefix("regla:")
    return any(
        isinstance(g, dict) and g.get("name") == nombre and g.get("action") == "escalate"
        for g in (getattr(spec, "guardrails", None) or [])
    )


def _http_for_tool(tool_name: str, declarative: dict[str, Any]) -> ScopedHttp:
    """`context.http` de la tool que se ejecuta (ADR-0052): única salida a red.

    Se acota a la allowlist de LA tool (no la unión de todas), para que una tool no
    pueda llamar a dominios autorizados para otra: la de un pack usa la
    `network_allowlist` de su módulo; la declarativa del tenant, la suya. Una tool
    registrada nunca toma la allowlist de una declarativa homónima (el host tiene
    prioridad, igual que al ejecutar).
    """
    from core.plugin_manager import plugin_manager

    registered = mcp_host.get_tool(tool_name)
    if registered is not None:
        return plugin_manager.scoped_http(registered.plugin_id)
    allowed = getattr(declarative.get(tool_name), "_allowed_domains", None) or []
    return ScopedHttp(list(allowed))


def _ejecutor_del_motor(conversation: Conversation, customer: Customer, spec):  # type: ignore[no-untyped-def]
    """Precondiciones del motor (HU-AOS-05): corren como cualquier acción del turno (permisos,
    salud del pack, auditoría), sin volver a pasar por el motor."""
    async def ejecutar(nombre: str, args: dict[str, Any], clave: str) -> dict[str, Any]:
        # Una precondición es una lectura: si la acción pide confirmación, no se ejecuta (y no deja
        # una confirmación v2 pendiente con los datos de la tarea).
        if _requiere_confirmacion(spec, nombre):
            return {"error": "precondicion_requiere_confirmacion"}
        llamada = LLMToolCall(id=clave, name=nombre, arguments=args)  # clave estable: idempotente
        return await _execute_tool_safely(conversation, customer, llamada, spec)

    return ejecutar


def _ejecutor_de_consulta(conversation: Conversation, customer: Customer):  # type: ignore[no-untyped-def]
    """Consultas entre agentes (HU-AOS-19, adenda de ADR-0116 §5): la acción corre con el spec, el
    binding y la identidad del agente que responde, sin escribir memoria, con auditoría y una
    clave idempotente. Una acción que pide confirmación en su binding no se ejecuta."""
    from core.agents.turno import agente_del_turno

    async def ejecutar(destino: AgenteCongelado, nombre: str, args: dict[str, Any], clave: str) -> dict[str, Any]:
        actual = release_vigente.vigente()
        if actual is None:
            return {"error": "consulta_sin_release"}
        spec = agente_del_turno(
            destino, release_vigente.kernel_del_turno(), skills=actual.skills, tenant_plugins=actual.tenant_plugins
        )
        if _requiere_confirmacion(spec, nombre):
            return {"error": "consulta_requiere_confirmacion"}
        llamada = LLMToolCall(id=clave, name=nombre, arguments=args)
        return await _execute_tool_safely(conversation, customer, llamada, spec, identidad=destino, solo_lectura=True)

    return ejecutar


# Estado y acción de auditoría de una acción que espera el sí del cliente: no ocurrió todavía.
STATUS_CONFIRMACION_REQUERIDA = "confirmation_required"


# `model` de la vuelta que pone el sistema: no la generó ningún LLM, así que no se cobra ni se cuenta.
MODELO_DEL_SISTEMA = "sistema"


def _llamada_aceptada(aceptada: pregunta_del_sistema.Aceptada) -> LLMResponse:
    # Id estable: un reintento del mismo turno no repite la acción (`idempotency_key`).
    llamada = LLMToolCall(id=f"si-{aceptada.mensaje_id}", name=aceptada.tool, arguments=aceptada.argumentos)
    return LLMResponse(content="", stop_reason="tool_use", tool_calls=[llamada], model=MODELO_DEL_SISTEMA)


def _contexto_de_la_pregunta(conversation: Conversation, customer: Customer) -> ToolContext:
    from core.mcp.sandbox import SandboxPrueba

    return new_tool_context(
        conversation_id=conversation.id,
        customer_id=customer.id,
        idempotency_key=f"{conversation.id}:pregunta",
        channel=conversation.channel,
        sandbox=SandboxPrueba.de_contexto(conversation.id) if is_panel_test(conversation) else None,
    )


def _ya_preguntada(
    nombre: str, argumentos: dict[str, Any], context: ToolContext
) -> Callable[[str], Awaitable[bool]] | None:
    """La comprobación de la tool atada a esta llamada (adenda 2026-12-22 de ADR-0050), o None si no la define."""
    herramienta = mcp_host.get_tool(nombre)
    if herramienta is None or herramienta.ya_preguntada is None or herramienta.side_effect != "write":
        return None  # lo irreversible siempre lo pregunta el sistema
    return partial(herramienta.ya_preguntada, dict(argumentos), context)


# "Afirmación de 'agendada' sin…" (guardrails de cierre de los packs): la etiqueta sale del código
# o de la config del negocio, nunca del borrador.
_ETIQUETA_DEL_GUARDRAIL = re.compile(r"(?:Afirmaci[oó]n|Negaci[oó]n) de '(\w{1,60})'")


def _etiqueta_del_bloqueo(reason: str, veredicto: Veredicto | None) -> str:
    """Qué afirmación bloqueó el turno, solo como etiqueta (para el rastro de la escalación)."""
    if veredicto is not None and veredicto.afirmacion:
        return veredicto.afirmacion
    detalle = reason.split(":", 1)[1].strip() if ":" in reason else ""
    encontrada = _ETIQUETA_DEL_GUARDRAIL.match(detalle)
    return encontrada.group(1) if encontrada else ""


def _modos_del_verificador(motor: Any) -> Modos:
    """Modos de horarios y preguntas (banderas `settings.agent_os` que el motor ya leyó) y el tope
    de preguntas del Coordinador congelado (HU-AOS-20 parte 3)."""
    from core.shared import release_vigente

    colaboracion = getattr(motor, "colaboracion", None)
    return Modos(
        horarios=getattr(colaboracion, "verificar_horarios", "shadow"),
        preguntas=getattr(colaboracion, "verificar_preguntas", "shadow"),
        max_preguntas=release_vigente.max_questions(),
    )


async def _estado_del_verificador(motor: ContextoMotor | None, referencias: list[str]) -> EstadoTareas | None:
    """El estado de las tareas para el verificador (HU-AOS-06): solo con motor; None
    (verificación sin estado, como siempre) si no hay motor o la lectura falla."""
    tareas = await motor.instantaneas() if motor is not None else None
    if tareas is None:
        return None
    return EstadoTareas(
        tareas=tuple(tareas),
        referencias_vigentes=tuple(referencias),
        datos_fijados=tuple(sorted(motor.datos_fijados)) if motor is not None else (),
    )


async def _ejecutar_comando(conversation: Conversation, motor: ContextoMotor, tool_call: LLMToolCall) -> dict[str, Any]:
    """Comando del hilo (HU-AOS-06): lo aplica el motor. La auditoría lleva solo las claves y el
    resultado en códigos (`task_events` es el registro); su actor no es `tool:*`, así que no
    vuelve como evidencia en turnos siguientes."""
    resultado = await motor.ejecutar_comando(tool_call.name, tool_call.arguments)
    await record_audit(
        actor="core:comando",
        action=tool_call.name,
        conversation_id=conversation.id,
        # Solo las claves del schema: un nombre de clave extra lo eligió el modelo (podría ser un
        # dato del cliente). Las demás solo se cuentan.
        input_data=comandos_del_hilo.claves_auditables(tool_call.name, tool_call.arguments),
        output_data={
            "ok": resultado.get("ok") is True,
            "errors": len(resultado.get("errors") or []),
            # Solo las claves de los errores (smoke de test 2026-10-20: un `actualizar_tarea` con
            # `errors: 1` no se pudo diagnosticar desde la base).
            "codigos": comandos_del_hilo.codigos_de_errores(resultado.get("errors") or []),
        },
    )
    return resultado


def resultado_auditable(herramienta: Any, nombre: str, result: dict[str, Any]) -> dict[str, Any]:
    """Lo que `audit_log` guarda del resultado de una tool: el resultado completo, o su
    `resumen_de_auditoria` si la tool lo define (ADR-0145 §4: solo ids y puntajes de los fragmentos
    de documentos, que se pueden borrar). Fail-closed: si el resumen falla, no se guarda nada."""
    resumen = getattr(herramienta, "resumen_de_auditoria", None)
    if resumen is None:
        return result
    try:
        return resumen(result)
    except Exception:
        log.warning("tool_audit_summary_failed", tool=nombre)
        return {"resumen_fallido": True}


async def _execute_tool_safely(
    conversation: Conversation,
    customer: Customer,
    tool_call: LLMToolCall,
    spec=None,  # type: ignore[no-untyped-def]
    motor: ContextoMotor | None = None,
    identidad: AgenteCongelado | None = None,
    solo_lectura: bool = False,
    *,
    ya_confirmada: bool = False,
    si_de: uuid.UUID | None = None,
    solo_abrir: bool = False,
) -> dict[str, Any]:
    """Ejecuta una tool aislando el error: un plugin roto se desactiva, el turno sigue.

    `identidad`/`solo_lectura` (HU-AOS-19): una consulta entre agentes corre con la identidad del
    agente que la responde y sin escribir memoria. `ya_confirmada` (SPEC-40, ADR-0172 §4): el
    cliente ya confirmó esta acción con el botón firmado `optc:` de una opción directa, así que
    se salta el `requiresConfirmation` del binding (no hay LLM que pida la confirmación). `si_de`: el «sí» con el que
    llama el sistema; solo vale si es lo último que escribió el cliente (`confirmacion_pendiente.resolver_llamada`).
    `solo_abrir`: una acción que pide confirmación solo deja su pendiente abierto, nunca se ejecuta."""
    # Una consulta entre agentes se audita como `query:` y no como `tool:`: no es evidencia de
    # que el agente del turno llamó la tool (`_historical_tool_results`).
    actor_de_auditoria = "query" if solo_lectura else "tool"
    if motor is not None and motor.es_comando(tool_call.name):
        return await _ejecutar_comando(conversation, motor, tool_call)
    from core.mcp.declarative import identidad_del_cliente, tools_for_spec
    from core.plugin_manager import plugin_manager

    declarative = {t.name: t for t in tools_for_spec(spec)} if spec is not None else {}
    agente = identidad or release_vigente.agente_del_turno()
    conocimiento = agente.content.get("knowledge") if agente is not None else None
    sandbox = None
    if is_panel_test(conversation):
        from core.mcp.sandbox import SandboxPrueba

        sandbox = SandboxPrueba.de_contexto(conversation.id)
    context = new_tool_context(
        conversation_id=conversation.id,
        customer_id=customer.id,
        idempotency_key=f"{conversation.id}:{tool_call.id}",
        channel=conversation.channel,
        http=_http_for_tool(tool_call.name, declarative),
        # `memory.writeNamespaces` del agente en foco (ADR-0114 §3, HU-AOS-15); None en legacy.
        write_namespaces=frozenset() if solo_lectura else release_vigente.write_namespaces_del_turno(),
        # Identidad del agente en foco y su `knowledge` congelado (ADR-0145 §5); None en legacy.
        agent_id=agente.agent_id if agente is not None else None,
        agent_version_id=agente.version_id if agente is not None else None,
        knowledge=conocimiento if isinstance(conocimiento, dict) else None,
        sandbox=sandbox,
        identidad_cliente=identidad_del_cliente(customer, conversation.id),
    )

    # Enablement + consentimiento de la tool por tenant (ADR-0019). Aunque las
    # skills se filtran en el prompt, un tool_call fuera de schema (p. ej.
    # inyección) no debe ejecutar tools de un pack que el tenant no tiene, ni
    # una tool deshabilitada por binding. La denegación es un error de negocio
    # limpio, SIN auto_disable.
    if spec is None and release_vigente.exige_concesion():
        denial: str | None = f"La herramienta '{tool_call.name}' no está disponible para este agente."
    elif spec is not None:
        # La consulta entre agentes no usa la concesión por procedimiento: exige binding del destino.
        denial = await _tool_denial(spec, tool_call.name, conversation.id, por_procedimiento=identidad is None)
    else:
        denial = None
    if denial is not None:
        result = {"error": denial}
        await record_audit(
            actor=f"{actor_de_auditoria}:{tool_call.name}",
            action="denied",
            conversation_id=conversation.id,
            input_data=tool_call.arguments,
            output_data=result,
        )
        return result

    # Motor de procedimientos (HU-AOS-05): con tarea en foco, una acción fuera de la etapa se
    # deniega y lo que compromete espera la confirmación del cliente, atada a estos argumentos.
    previo = await motor.antes_de_accion(tool_call.name, tool_call.arguments) if motor is not None else None
    if previo is not None and (decision := previo.decision) is not None:
        await record_audit(
            actor=f"{actor_de_auditoria}:{tool_call.name}",
            action=decision.auditoria,
            conversation_id=conversation.id,
            # Sin los valores (pueden traer datos del cliente): solo las claves y el hash.
            input_data={"keys": sorted(tool_call.arguments)[:40], "args_hash": decision.args_hash},
            output_data=decision.resultado,
        )
        return decision.resultado
    # HU-AOS-07: con la acción gobernada, se ejecutan los argumentos ligados a los datos de la
    # tarea (los mismos que firma la confirmación); el historial del modelo no se toca.
    argumentos = previo.args if previo is not None and previo.args is not None else tool_call.arguments

    # v2.0.0 (ADR-0050, adenda HU-ARCH-36): human-in-the-loop. Una acción `sensible` o con
    # `requiresConfirmation` en su binding no ejecuta de una: la primera llamada deja el pedido
    # pendiente y se lo devuelve al modelo para que pregunte al cliente; la repetición con los
    # MISMOS argumentos solo ejecuta si el cliente contestó en un mensaje posterior.
    # Con la acción gobernada por la etapa en foco (leída bajo lock), la confirmación es la del
    # motor, que también aplica el `requiresConfirmation` del binding (ADR-0113 §4).
    gobernada = previo is not None and previo.gobernada
    if (
        spec is not None
        # Con `solo_abrir` no se ejecuta ni la que el recorrido permitiría: la pidió el sistema, no el cliente.
        and (solo_abrir or not gobernada)
        and not ya_confirmada
        and _requiere_confirmacion(spec, tool_call.name)
        and not await confirmacion_pendiente.resolver_llamada(
            conversation.tenant_id,
            conversation.id,
            tool_call.name,
            tool_call.arguments,
            _ya_preguntada(tool_call.name, tool_call.arguments, context),
            si_de,
            solo_abrir,
        )
    ):
        result = {
            "status": STATUS_CONFIRMACION_REQUERIDA,
            "message": confirmacion_pendiente.mensaje_al_modelo(tool_call.name),
        }
        await record_audit(
            actor=f"{actor_de_auditoria}:{tool_call.name}",
            action=STATUS_CONFIRMACION_REQUERIDA,
            conversation_id=conversation.id,
            input_data=tool_call.arguments,
            output_data=result,
        )
        return result

    if tool_call.name == "update_customer_profile":
        # ADR-0205 §5: desde la recepción del Coordinador solo se guardan los datos de contacto. Lo hace cumplir el
        # host con la lista de la vista, no una rama dentro de la tool compartida.
        from core.agents.recepcion import atributos_de_recepcion, es_vista_de_recepcion

        if es_vista_de_recepcion(agente):
            argumentos, descartados = atributos_de_recepcion(dict(argumentos))
            if descartados:
                log.info("recepcion_atributos_descartados", claves=descartados)

    try:
        # Prioridad al host: una tool declarativa NO puede shadowear una tool
        # registrada (evita que un tenant redefina una tool nativa/pack).
        if tool_call.name in declarative and mcp_host.get_tool(tool_call.name) is None:
            # Tool declarativa del tenant (ADR-0052): se ejecuta con su handler
            # (ScopedHttp acotado), no vía mcp_host (que no la conoce). `ejecutar_tool`
            # aplica el sandbox del canal `test` igual que a las tools registradas.
            result = await ejecutar_tool(declarative[tool_call.name], argumentos, context)
            # Una tool declarativa devuelve lo que responde una API externa: es dato, no
            # instrucción (invariante 7). Nunca puede pedir relevo humano; solo las tools
            # registradas (pack/core) escalan.
            if isinstance(result, dict):
                result.pop("escalate", None)
        else:
            result = await mcp_host.execute_tool(tool_call.name, argumentos, context)
    except BusinessError as exc:
        # Rechazo de negocio (HU-ARCH-18): resultado controlado, el pack SIGUE
        # habilitado. Cubre tools declarativas que no pasan por el host.
        log.info("tool_business_error", tool=tool_call.name, error=exc.message)
        result = exc.as_result()
    except PluginError as exc:
        # Las tools del CORE ("core") no se auto-desactivan: el core no se apaga a sí mismo.
        if exc.plugin_id != "core" and is_test_channel(conversation.channel):
            # Una prueba (panel o evals) no apaga el pack del negocio: el fallo se registra y la
            # conversación real sigue con el pack habilitado. El turno responde igual con el error.
            log.warning("plugin_error_en_prueba", plugin=exc.plugin_id, tool=tool_call.name, error=str(exc))
        elif exc.plugin_id != "core":
            # Acotado al tenant de ESTA conversación (ADR-0024): no apaga el
            # plugin para los demás tenants que nunca tuvieron el problema.
            await plugin_manager.auto_disable_for_tenant(get_current_tenant_id(), exc.plugin_id, str(exc))
        result = {
            "error": "La herramienta no está disponible en este momento. "
            "Discúlpate y ofrece escalar a un asesor humano si es necesario."
        }
    # HU-AOS-47: procedencia del registro que creó la acción (solo tools registradas que la
    # declaran, solo con release v3; best-effort). Antes de `tras_accion`, que transforma `result`.
    herramienta = mcp_host.get_tool(tool_call.name)
    await procedencia.registrar(herramienta, result, conversation.id)
    auditado = resultado_auditable(herramienta, tool_call.name, result)
    await record_audit(
        actor=f"{actor_de_auditoria}:{tool_call.name}",
        action="execute",
        conversation_id=conversation.id,
        # Lo que mandó el modelo: los datos ligados que completó el motor (PII de la tarea) no se
        # copian a la auditoría. Un toque de opción directa (`ya_confirmada`) trae los valores del
        # contexto del envío (datos del cliente): solo las claves y el hash, como la rama del motor.
        input_data=_entrada_auditable(tool_call, ya_confirmada),
        # Se incluye `_tool_name` para que `_historical_tool_results` pueda
        # reconstruir qué tools se llamaron en turnos anteriores (lo usa el
        # guardrail declarativo `required_tool`, ADR-0051).
        # Con `resumen_de_auditoria`, solo ids y puntajes (ADR-0145 §4: borrar un documento
        # borra su texto; la auditoría no lo conserva).
        output_data={**auditado, TOOL_NAME_KEY: tool_call.name},
    )
    if motor is not None:
        result = await motor.tras_accion(tool_call.name, argumentos, result, previo)
    return result


async def _connections_ok(tool, connected_types: set[str]) -> bool:  # type: ignore[no-untyped-def]
    """True si la tool puede ofrecerse según las conexiones del tenant (ADR-0072).

    Si la tool declara `connection_predicate` (ADR-0084), es ella quien decide POR
    REQUEST (requisito dependiente de la config del pack, p. ej. pack-calendar en
    modo `interno` vs `google`). Un predicado que falla deniega (fail-closed): no se
    ofrece una tool cuyo requisito no pudimos evaluar.
    """
    predicate = getattr(tool, "connection_predicate", None)
    if predicate is not None:
        try:
            return bool(await predicate(connected_types))
        except Exception:
            return False
    required = getattr(tool, "requires_connection_types", None) or []
    return all(t in connected_types for t in required)


def _entrada_auditable(tool_call: LLMToolCall, ya_confirmada: bool) -> dict[str, Any]:
    if not ya_confirmada:
        return tool_call.arguments
    from core.kernel.opciones.payload import hash_de_argumentos

    return {"keys": sorted(tool_call.arguments)[:40], "args_hash": hash_de_argumentos(tool_call.name, tool_call.arguments)}


def _en_esta_superficie(tool: Any) -> bool:
    return superficie.admite_herramienta(tool.name, getattr(tool, "solo_en_superficie", ""))


def _por_procedimiento() -> frozenset[str]:
    """Acciones de los procedimientos que la versión del agente en foco declara (ADR-0118 §3): los
    publicados y los abiertos del flujo. Vacío con `release/1` (regla transitoria) o sin foco."""
    actual = release_vigente.vigente()
    agente = release_vigente.agente_del_turno()
    if actual is None or agente is None or actual.procedimientos_por_agente is None:
        return frozenset()
    declarados = {
        str(p.get("id")) for p in agente.content.get("procedures") or [] if isinstance(p, dict)
    }
    propios = [*(release_vigente.procedimientos_del_agente() or {}).values()]
    propios += [actual.procedimientos[pid] for pid in sorted(declarados) if pid in actual.procedimientos]
    return acciones_de_procedimientos(propios)


def _concedida(  # type: ignore[no-untyped-def]
    spec, tool_name: str, *, es_declarativa: bool, de_procedimientos: frozenset[str] = frozenset()
) -> bool:
    """¿La versión del agente en foco concede la acción? Binding, declarativa o procedimiento declarado
    (ADR-0118 §3). Sin agente en foco no hay versión publicada que conceda: el spec v2 es mutable."""
    if release_vigente.agente_del_turno() is None:
        return False
    return (
        es_declarativa
        or tool_name in de_procedimientos
        or any(b.tool == tool_name for b in spec.tools)
        or _concedida_por_otra(spec, tool_name, de_procedimientos)
    )


def _concedida_por_otra(spec, tool_name: str, de_procedimientos: frozenset[str]) -> bool:  # type: ignore[no-untyped-def]
    """Una tool que solo existe en una superficie también la usa quien ya puede usar `concedida_por`, que es más
    (ADR-0235, excepción a ADR-0118 §3). Se mira lo que la versión declara, no lo que hoy se ofrece."""
    tool = mcp_host.get_tool(tool_name)
    mayor = getattr(tool, "concedida_por", "")
    if not mayor or not getattr(tool, "solo_en_superficie", ""):
        return False
    binding = next((b for b in spec.tools if b.tool == mayor), None)
    return binding.enabled if binding is not None else mayor in de_procedimientos


def _solo_las_concedidas(spec, tools: list[Any]) -> list[Any]:  # type: ignore[no-untyped-def]
    """Con v3 no se ofrece lo que se negaría al ejecutar (HU-ARCH-34). Va antes del motor: los bloques
    fijos compilados (HU-AOS-35) no cambian y los comandos del hilo se agregan después."""
    if not release_vigente.exige_concesion():
        return tools
    from core.mcp.declarative import tools_for_spec

    deshabilitadas = {b.tool for b in spec.tools if not b.enabled}
    declarativas = {t.name for t in tools_for_spec(spec)}
    de_procedimientos = _por_procedimiento()
    return [
        t
        for t in tools
        if t.name not in deshabilitadas
        and _concedida(
            spec,
            t.name,
            es_declarativa=t.name in declarativas and mcp_host.get_tool(t.name) is None,
            de_procedimientos=de_procedimientos,
        )
    ]


async def _tool_denial(
    spec, tool_name: str, conversation_id: uuid.UUID | None = None, *, por_procedimiento: bool = True
) -> str | None:
    """Razón de denegación de una tool según el AgentSpec (ADR-0019/ADR-0050), o None.

    - La tool de un pack NO habilitado se deniega: defensa en profundidad, el
      prompt ya filtra skills pero un tool_call fuera de schema (inyección) no
      debe ejecutar tools de un pack que el tenant no tiene.
    - La tool de un plugin con salud rota PARA ESTE TENANT (ADR-0024) también
      se deniega acá -- mismo camino de defensa en profundidad que el punto
      anterior, para un tool_call fuera de schema.
    - Si hay ToolBinding con enabled=false se deniega. En v3 lo que la versión no concede no corre
      (HU-ARCH-34, enmienda de ADR-0019); en legacy, sin binding la tool corre y queda el evento.
    - v2.0.0 (ADR-0050): un binding con `maxCallsPerConversation` limita cuántas
      veces puede llamarse esa tool en la MISMA conversación (corta abuso/costo);
      `scopes` es autorización fina que un guardrail/pack puede exigir.
    """
    from core.mcp.declarative import tools_for_spec
    from core.plugin_manager import plugin_manager

    tool = mcp_host.get_tool(tool_name)
    if not superficie.admite_herramienta(tool_name, getattr(tool, "solo_en_superficie", "")):
        # También un botón tocado antes del turno, el motor o un encargo: todos ejecutan por aquí (ADR-0235).
        return f"La herramienta '{tool_name}' no está disponible en esta página."
    declarative_names = {t.name for t in tools_for_spec(spec)}
    if tool is None and tool_name not in declarative_names:
        # No es una tool registrada ni declarativa del tenant: no debe ejecutarse
        # (defensa en profundidad ante un tool_call fuera de schema).
        return f"La herramienta '{tool_name}' no está disponible para este tenant."
    if tool is not None:
        if tool.plugin_id not in enabled_packs(spec):
            return f"La herramienta '{tool_name}' no está disponible para este tenant."
        tenant_id = get_current_tenant_id()
        if tenant_id is not None and await plugin_manager.is_disabled_for_tenant(tenant_id, tool.plugin_id):
            return f"La herramienta '{tool_name}' no está disponible en este momento."
        predicate = getattr(tool, "connection_predicate", None)
        if predicate is not None:
            # Requisito config-dependente (ADR-0084): se reevalúa a mitad de turno.
            from core.gateway.connections import active_connection_type_ids

            connected = await active_connection_type_ids(tenant_id)
            try:
                ok = bool(await predicate(connected))
            except Exception:
                ok = False
            if not ok:
                return f"La herramienta '{tool_name}' no está disponible en este momento."
        elif tool.requires_connection_types:
            # Revocación a mitad de turno (ADR-0072): el pre-prompt ya la filtró,
            # pero un tool_call que llegó con la conexión ya caída se deniega acá.
            from core.gateway.connections import active_connection_type_ids

            connected = await active_connection_type_ids(tenant_id)
            missing = [rt for rt in tool.requires_connection_types if rt not in connected]
            if missing:
                return (
                    f"La herramienta '{tool_name}' no está disponible: falta conectar "
                    f"{', '.join(missing)}."
                )
    es_declarativa = tool is None and tool_name in declarative_names
    if release_vigente.exige_concesion():
        de_procedimientos = _por_procedimiento() if por_procedimiento else frozenset()
        if not _concedida(spec, tool_name, es_declarativa=es_declarativa, de_procedimientos=de_procedimientos):
            log.warning("tool_sin_binding", tenant_id=str(get_current_tenant_id()), tool=tool_name)
            return f"La herramienta '{tool_name}' no está disponible para este agente."
    elif not es_declarativa and not any(b.tool == tool_name for b in spec.tools):
        log.info("tool_sin_binding_legacy", tenant_id=str(get_current_tenant_id()), tool=tool_name)
    for binding in spec.tools:
        if binding.tool != tool_name:
            continue
        if not binding.enabled:
            return f"La herramienta '{tool_name}' está deshabilitada para este tenant."
        # v2.0.0 (ADR-0050): autorización fina. Si la tool declara scopes que
        # requiere y el binding del tenant no los concede, se deniega.
        if tool is not None and tool.scopes:
            granted = set(binding.scopes or [])
            missing = [s for s in tool.scopes if s not in granted]
            if missing:
                return (
                    f"La herramienta '{tool_name}' requiere permisos que este negocio "
                    f"no tiene concedidos ({', '.join(missing)})."
                )
        if binding.maxCallsPerConversation is not None and conversation_id is not None:
            used = await _tool_calls_in_conversation(conversation_id, tool_name)
            if used >= binding.maxCallsPerConversation:
                return (
                    f"Llegaste al máximo de llamadas a '{tool_name}' en esta conversación "
                    f"({binding.maxCallsPerConversation})."
                )
    return None


def _binding_requires_confirmation(spec, tool_name: str) -> bool:  # type: ignore[no-untyped-def]
    for binding in spec.tools:
        if binding.tool == tool_name:
            return bool(binding.requiresConfirmation)
    return False


def _requiere_confirmacion(spec, tool_name: str) -> bool:  # type: ignore[no-untyped-def]
    """Lo pide el binding o la marca `sensible` de la tool (adenda HU-ARCH-36 de ADR-0050): un binding
    en `false` no quita ese piso. Las declarativas no están en el host: su `sensible` (todo POST) se
    lee de las que arma `tools_for_spec`, así que escribir sin confirmar ya no depende de la casilla."""
    if _binding_requires_confirmation(spec, tool_name):
        return True
    herramienta = mcp_host.get_tool(tool_name)
    if herramienta is None:
        from core.mcp.declarative import tools_for_spec

        herramienta = next((t for t in tools_for_spec(spec) if t.name == tool_name), None)
    return herramienta is not None and herramienta.sensible


async def _tool_calls_in_conversation(conversation_id: uuid.UUID, tool_name: str) -> int:
    """Cuántas veces se EJECUTÓ `tool_name` en esta conversación (audit_log, ADR-0050).

    Solo cuenta `action="execute"`: las denegaciones y los pedidos de confirmación
    no deben consumir el cupo de `maxCallsPerConversation`.
    """
    async with get_session() as session:
        return (
            await session.execute(
                select(func.count())
                .select_from(AuditLog)
                .where(
                    AuditLog.tenant_id == get_current_tenant_id(),
                    AuditLog.conversation_id == conversation_id,
                    AuditLog.actor == f"tool:{tool_name}",
                    AuditLog.action == "execute",
                )
            )
        ).scalar_one()


async def _historical_tool_results(conversation_id: uuid.UUID) -> list[dict[str, Any]]:
    """Resultados de tools de turnos ANTERIORES de esta conversación.

    `_load_history` no sirve para esto: colapsa la historia a texto plano
    user/assistant y descarta el JSON de cada tool_result. `audit_log` es la
    única fuente que los conserva (insert-only, ADR de auditoría) -- se usa
    solo para alimentar el verificador y los guardrails, nunca para
    construir el prompt ni la respuesta final.
    """
    async with get_session() as session:
        result = await session.execute(
            select(AuditLog.output)
            .where(
                # tenant_id explícito -- defensa en profundidad además de RLS,
                # mismo criterio que el resto de queries sensibles del repo
                # (auditor-multitenant, 2026-09-11).
                AuditLog.tenant_id == get_current_tenant_id(),
                AuditLog.conversation_id == conversation_id,
                AuditLog.actor.like("tool:%"),
                AuditLog.output.is_not(None),
            )
            .order_by(AuditLog.created_at.desc())
            .limit(40)
        )
        # Turnos ANTERIORES (HU-COM-02): no respaldan una afirmación de cierre
        # del turno actual. Sí alimentan la verificación de montos (montos ya vistos).
        return [
            {**row, "_current_turn": False}
            for row in result.scalars().all()
            if row is not None
        ]


HISTORIAL_RESPALDO_MAX = 40


async def _load_history(conversation_id: uuid.UUID, short_term_turns: int | None = None) -> list[LLMMessage]:
    """Working memory (Redis) con fallback a Postgres.

    El respaldo trae los mensajes MÁS RECIENTES (no los más antiguos), en orden cronológico, y
    respeta `shortTermTurns` del spec igual que la memoria de trabajo; el tope de siempre
    (`HISTORIAL_RESPALDO_MAX`) sigue siendo el máximo, para no subir el costo del prompt."""
    turns = await working_memory.get_recent_turns(conversation_id)
    if turns:
        return [
            LLMMessage(role=t["role"], content=t["content"])
            for t in turns
            if t["role"] in ("user", "assistant") and t.get("content")
        ]

    limite = HISTORIAL_RESPALDO_MAX
    if short_term_turns and short_term_turns > 0:
        limite = min(limite, short_term_turns)
    async with get_session() as session:
        result = await session.execute(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                # tenant_id explícito -- defensa en profundidad además de RLS.
                Message.tenant_id == get_current_tenant_id(),
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(limite)
        )
        rows = list(reversed(result.scalars().all()))
    history: list[LLMMessage] = []
    for row in rows:
        role = "user" if row.direction == "inbound" else "assistant"
        if row.content:
            # La nota de voz guarda solo su marca en `content`: el texto está en la transcripción.
            contenido = (
                texto_para_agente(row.content, row.media_type, row.media_transcription)
                if role == "user"
                else row.content
            )
            history.append(LLMMessage(role=role, content=contenido))
    return history


_CORTESIA = re.compile(
    r"^[\s¿¡]*(?:hola+|holis|buen(?:os|as)(?:\s+d[ií]as|\s+tardes|\s+noches)?|hey|"
    r"qu[eé]\s+tal|gracias|muchas\s+gracias|mil\s+gracias|ok(?:ay)?|listo|perfecto|"
    r"de\s+acuerdo|entendido|dale)[\s!.,;…?¡]*$",
    re.IGNORECASE,
)


def _es_cortesia(texto: str) -> bool:
    """True para saludos, agradecimientos y confirmaciones sueltas: no son una
    petición que el asistente haya dejado sin atender."""
    return bool(_CORTESIA.match((texto or "").strip()))


def _pregunta_de_avance(texto: str) -> bool:
    """True si el asistente pregunta algo (pide un dato o confirma): el turno
    avanza aunque no haya llamado tools."""
    return "?" in texto or "¿" in texto


async def _accion_por_confirmar(conversation: Conversation, ofrecidas: list[Any]) -> str:
    """El pendiente que el cliente acaba de contestar, si su acción se ofrece en este turno."""
    if not isinstance(conversation.state.get(confirmacion_pendiente.CLAVE), dict):
        return ""
    # Se relee: el pendiente se descarta en este mismo turno si lo que se preguntó ya no vale.
    async with get_session() as session:
        actual = await get_owned(session, Conversation, conversation.id, conversation.tenant_id)
        pendiente = actual.state.get(confirmacion_pendiente.CLAVE) if actual is not None else None
    if not isinstance(pendiente, dict):
        return ""
    herramienta = next((t for t in ofrecidas if t.name == pendiente.get("tool")), None)
    if herramienta is None:
        return ""
    propiedades = (herramienta.parameters or {}).get("properties") or {}
    return await confirmacion_pendiente.para_prompt(conversation.tenant_id, conversation.id, pendiente, propiedades)


def _turno_avanza_sin_tools(latest_message: str, final_text: str, hubo_tools: bool) -> bool:
    """¿El turno representa avance para el autoescalado por turnos sin resolver
    (ADR-0051, enmendada por ADR-0104)?

    Cuenta como avance si hubo tools, si el asistente pregunta algo para
    avanzar, o si el mensaje del cliente es una cortesía suelta. Así tres
    "Hola" seguidos (o un ciclo de preguntas de datos) no escalan la
    conversación ni pausan el bot."""
    return hubo_tools or _pregunta_de_avance(final_text) or _es_cortesia(latest_message)


async def _close_turn(
    conversation_id: uuid.UUID,
    spec,  # type: ignore[no-untyped-def]
    app_settings: AppSettings | None,
    usage: _TurnUsage,
    turn_span,  # type: ignore[no-untyped-def]
    latest_message: str,
    final_text: str,
    *,
    resolved: bool,
    image_url: str | None,
    count_unresolved: bool = True,
) -> TurnResult:
    """Cierra un turno que respondió: memoria, ledger y autoescalado por turnos
    sin resolver (ADR-0051). Lo comparten la respuesta normal y la neutral del
    guardrail (ADR-0092)."""
    unresolved = await _finish_turn(
        conversation_id,
        final_text,
        latest_message,
        resolved=resolved,
        count_unresolved=count_unresolved,
        short_term_turns=spec.memory.shortTermTurns,
    )
    await _write_usage_ledger(conversation_id, spec, usage, turn_span)
    # Autoescalado por turnos sin resolver (ADR-0051, operativo en AppSettings).
    threshold = leer_entero(
        (app_settings.escalation_config or {}) if app_settings else None, "auto_escalate_after_turns", 0
    )
    if threshold > 0 and unresolved >= threshold:
        await escalate(
            conversation_id, reason="turns_unresolved", summary=f"{unresolved} turnos sin resolver"
        )
        usage.escalated = True
        escalation_text = await load_response(spec, "escalation") or ESCALATION_REPLY
        return TurnResult(
            text=final_text + "\n\n" + escalation_text,
            escalated=True,
            image_url=image_url,
            simulado=consumir_simulado(),
        )
    return TurnResult(text=final_text, image_url=image_url, simulado=consumir_simulado())


async def _finish_turn(
    conversation_id: uuid.UUID,
    response_text: str,
    user_message: str,
    resolved: bool,
    count_unresolved: bool = True,
    short_term_turns: int | None = None,
) -> int:
    """Cierra el turno y devuelve `turnos_sin_resolver` (para autoescalado, ADR-0051).

    Con `count_unresolved=False` (ADR-0104) el contador queda como estaba: el
    turno ni suma ni reinicia (cortesías y preguntas de avance)."""
    await working_memory.append_turn(
        conversation_id, "user", user_message, max_turns=short_term_turns
    )
    await working_memory.append_turn(
        conversation_id, "assistant", response_text, max_turns=short_term_turns
    )

    unresolved = 0
    async with get_session() as session:
        # Con candado: `state` se reescribe entero y puede traer un pendiente de confirmación.
        conversation = await session.get(Conversation, conversation_id, with_for_update=True)
        if conversation is not None:
            state = dict(conversation.state)
            anterior = int(state.get("turnos_sin_resolver", 0))
            if resolved:
                unresolved = 0
            elif count_unresolved:
                unresolved = anterior + 1
            else:
                unresolved = anterior
            state["turnos_sin_resolver"] = unresolved
            conversation.state = state

    # Memoria semántica: guardar el intercambio para recall futuro (best-effort)
    await vector_memory.store_memory(
        content=f"Cliente: {user_message[:300]} | Asistente: {response_text[:300]}",
        conversation_id=conversation_id,
    )
    return unresolved


def _response_cost(provider, response) -> float:  # type: ignore[no-untyped-def]
    """Costo USD de una respuesta según el pricing del provider que la sirvió.

    Antes esto importaba SIEMPRE el pricing de openai_compatible, sin mirar
    qué provider respondió. Con Anthropic activo, response.model nunca
    matcheaba ese dict y el costo quedaba en $0.00 — silenciosamente mal en
    usage_ledger, la fuente de facturación (ADR-0008).
    """
    from core.llm.base import costo_de_respuesta

    return costo_de_respuesta(provider, response.usage)


async def _mark_budget_exhausted(conversation_id: uuid.UUID) -> None:
    """Marca la conversación para que los próximos inbound no gasten LLM (ADR-0015)."""
    async with get_session() as session:
        conversation = await session.get(Conversation, conversation_id, with_for_update=True)
        if conversation is not None:
            state = dict(conversation.state)
            state["budget_exhausted"] = True
            conversation.state = state


def _resolved_model(  # type: ignore[no-untyped-def]
    app_settings: AppSettings | None, spec, env_model: str, *, techo: str | None = None
) -> str:
    """Prioridad: BYOK del panel > nivel efectivo según el plan > spec.model.primary > env (ADR-0210 §4).

    El nivel efectivo es el techo del plan (`techo`): el modelo que sale no sube por encima de él. Con llave
    propia `techo` es None y no recorta nada."""
    if app_settings and app_settings.llm_model:
        modelo = app_settings.llm_model
    elif spec is not None and spec.model.primary:
        modelo = spec.model.primary
    else:
        modelo = env_model
    return recortar(modelo, techo)  # type: ignore[arg-type]


async def _techo_del_turno(app_settings: AppSettings | None) -> str | None:
    """Nivel de IA más alto que incluye el plan del negocio (ADR-0210 §4). None con llave propia: ahí manda el
    modelo del negocio y solo se cobra el fee (§7)."""
    if _usa_llave_propia(app_settings):
        return None
    return await techo_del_negocio(get_current_tenant_id())


def _resolved_provider(  # type: ignore[no-untyped-def]
    app_settings: AppSettings | None, model: str, thinking: bool | None = None
):
    """BYOK: la config de BD (panel) tiene prioridad sobre el .env.

    `thinking`: en DeepSeek V4, `True` para turnos de razonamiento; `False` para
    el turno normal (el ID explícito lo encendería solo). `None` no lo envía.
    """
    provider_key = None
    api_key = None
    if app_settings and app_settings.llm_provider:
        provider_key = app_settings.llm_provider
        if _usa_llave_propia(app_settings):
            api_key = get_secret_box().decrypt(app_settings.llm_api_key_encrypted or "")
    return resolve_provider(provider_key=provider_key, api_key=api_key, model=model, thinking=thinking)


def _usa_llave_propia(app_settings: AppSettings | None) -> bool:
    """BYOK: el negocio configuró proveedor y llave en el panel. Misma condición con la que
    `_resolved_provider` usa su llave y con la que el crédito cobra solo el fee (ADR-0144)."""
    return bool(app_settings and app_settings.llm_provider and app_settings.llm_api_key_encrypted)


def _politica_del_turno(  # type: ignore[no-untyped-def]
    motor: ContextoMotor | None, app_settings: AppSettings | None, spec, routing, *, techo: str | None = None
):
    """Política de modelo por riesgo del turno (HU-AOS-09, ADR-0132), o None.

    Solo con motor (todo turno con negocio). Riesgo alto: la etapa en foco al empezar
    el turno declara `risk: high` (y el router no eligió ya el modo de razonamiento sin tools).
    Respaldo del verificador: `spec.model.fallback`, solo si es de la misma familia que el modelo
    del turno (con otro proveedor fallaría siempre); si no, se anota `respaldo_no_disponible`."""
    if motor is None:
        return None
    from core.kernel.politica_modelo import (
        PoliticaDelTurno,
        decidir,
        misma_familia,
        politica_por_defecto,
    )
    from core.llm.openai_compatible import OpenAICompatibleProvider

    alto = eleccion = None
    if routing.reason == "default":
        eleccion = decidir(motor.riesgo_alto, politica_por_defecto(), routing.model, techo=techo)
        if eleccion is not None:
            alto = _resolved_provider(app_settings, eleccion.model, thinking=eleccion.thinking)
            if isinstance(alto, OpenAICompatibleProvider):
                alto.reintentar_4xx = False  # un 400 degrada ya, sin 4,5 s de reintentos
    fallback = recortar(spec.model.fallback, techo) if spec.model.fallback else spec.model.fallback
    declarado = bool(fallback) and fallback != routing.model
    respaldo = (
        _resolved_provider_fallback(app_settings, fallback)
        if declarado and misma_familia(fallback, routing.model)
        else None
    )
    if alto is None and not declarado:
        return None
    return PoliticaDelTurno(alto=alto, eleccion=eleccion, respaldo=respaldo, hay_respaldo_declarado=declarado)


def _resolved_provider_fallback(app_settings: AppSettings | None, model: str):  # type: ignore[no-untyped-def]
    """Provider para el modelo de fallback (ADR-0050).

    Reusa la MISMA config del primario (BYOK del panel o .env) y solo cambia el
    modelo. No se clona el provider: se resuelve de nuevo con
    `resolve_provider`, que arma un provider válido para ese modelo.
    """
    provider_key = None
    api_key = None
    if app_settings and app_settings.llm_provider:
        provider_key = app_settings.llm_provider
        if _usa_llave_propia(app_settings):
            api_key = get_secret_box().decrypt(app_settings.llm_api_key_encrypted or "")
    return resolve_provider(provider_key=provider_key, api_key=api_key, model=model)
