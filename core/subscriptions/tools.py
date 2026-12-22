"""Tools del core para suscripciones (HU-SUB-01, ADR-0106).

Un solo juego de tools para el LLM — `sub_consultar`, `sub_link_pago`,
`sub_pausar`, `sub_cancelar`, `sub_cambiar_plan` — definido en el core y
despachado al proveedor del negocio (`subscription_registry`). Se ofrecen solo
cuando el tenant tiene un proveedor de suscripciones habilitado (predicado por
request): los demás negocios nunca las ven.

Las tools son plomería de despacho: no tocan modelos ni pasarelas. El error de
negocio del proveedor (`SubscriptionError`) ya sale como resultado controlado.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any, ClassVar

from core.datos_cliente.guardar import guardar as guardar_datos
from core.kernel.oferta import sin_motor_activo, solo_con_motor_activo
from core.mcp.types import BaseSkill, MCPTool, ToolContext
from core.memory.facts import HechoInvalido, NamespaceNoConcedido
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from core.subscriptions import (
    PlanSnapshot,
    SubscriptionCapability,
    SubscriptionError,
    SubscriptionView,
    capability_del_negocio,
    cotizar_cambio,
    soporta_cotizacion,
    subscription_registry,
    verificacion_correo,
)
from core.subscriptions import (
    sandbox as sandbox_prueba,
)

log = get_logger(__name__)


# Id de la acción registrada por el pack (`pack_subscriptions.datos.ACCION_INSCRIBIRSE`): el core no importa de un
# pack; un test fija que las dos cadenas coinciden.
ACCION_INSCRIBIRSE = "suscripciones.inscribirse"
# Dato de la inscripción -> clave canónica del perfil del cliente (`core.memory.perfil`). El documento no entra: el
# pack no lo guarda ni siquiera en la suscripción (solo alimenta la huella del antiabuso).
_PERFIL_DE_DATO = {"nombre": "name", "email": "email", "telefono": "phone"}
_TOPE_DE_DATO = {"nombre": 120, "email": 254, "telefono": 40}


async def _guardar_en_perfil(ctx: ToolContext, datos: dict[str, Any]) -> None:
    """Copia a la ficha del cliente lo que dio para inscribirse, por la puerta de los agentes (ADR-0179 §10, con los
    `writeNamespaces` del agente, ADR-0114 §3). Se hace ANTES de inscribir: si la inscripción se rechaza o falla, lo
    que el cliente ya dijo igual queda en su ficha y no se le vuelve a pedir. Nunca rompe la inscripción."""
    valores = {}
    for dato, clave in _PERFIL_DE_DATO.items():
        # Mismos topes y minúsculas del correo que la suscripción (`inscripcion.validar_datos`): ficha y alta no difieren.
        texto = " ".join(str(datos.get(dato) or "").split())[: _TOPE_DE_DATO[dato]]
        if texto:
            valores[clave] = texto.lower() if dato == "email" else texto
    if not valores:
        return
    try:
        await guardar_datos(
            ctx.customer_id,
            valores,
            accion=ACCION_INSCRIBIRSE,
            source="tool",
            concedidos=ctx.write_namespaces,
            agent_id=ctx.agent_id,
        )
    except NamespaceNoConcedido:
        log.info("subs_perfil_no_concedido", n=len(valores))
    except HechoInvalido:
        log.warning("subs_perfil_dato_no_admitido", claves=sorted(valores))
    except Exception:
        log.warning("subs_perfil_no_guardado", exc_info=True)


async def _capability(ctx: ToolContext) -> SubscriptionCapability:
    """Proveedor del negocio de la conversación (fail-closed)."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise SubscriptionError("Sin negocio en contexto para suscripciones.", code="sin_negocio")
    cap = await capability_del_negocio(tenant_id)
    if cap is None:
        raise SubscriptionError(
            "Este negocio no tiene un proveedor de suscripciones habilitado.",
            code="sin_proveedor",
        )
    return cap


async def _suscripcion_del_cliente(
    ctx: ToolContext, *, gestionable: bool = False, numero_publico: str | None = None
) -> SubscriptionView | None:
    """La suscripción vigente del cliente sobre la que actúa una tool.

    HU-INMO-08 (ADR-0160 §4): con varias candidatas no se toma la más reciente, se pide cuál (`numero_publico`).
    `gestionable=True` (pausar, cancelar, cambiar de plan) deja fuera las de `autogestion=false` (un contrato de
    plazo fijo): si el cliente solo tiene de esas, `sin_autogestion` con escalamiento, no «no tienes suscripción»."""
    cap = await _capability(ctx)
    suscripciones = await cap.list_for_customer(ctx.customer_id)
    activas = [s for s in suscripciones if s.get("estado") != "cancelada"]
    if numero_publico:
        activas = [s for s in activas if s.get("numero_publico") == numero_publico.strip()]
    if gestionable:
        propias = [s for s in activas if s.get("autogestion", True)]
        if activas and not propias:
            raise SubscriptionError(
                "Esa suscripción la gestiona el equipo del negocio: no se pausa, cancela ni cambia por chat.",
                code="sin_autogestion",
                escalate=True,
            )
        activas = propias
    if len(activas) > 1:
        raise SubscriptionError(
            "El cliente tiene varias suscripciones: pregúntale cuál (por su número) y vuelve a llamar con numero_publico.",
            code="varias_suscripciones",
            data={
                "opciones": [
                    {"numero_publico": s.get("numero_publico"), "concepto": s.get("plan"), "estado": s.get("estado")}
                    for s in activas
                ]
            },
        )
    return activas[0] if activas else None


def _numero(arguments: dict[str, Any]) -> str | None:
    valor = arguments.get("numero_publico")
    return valor.strip()[:40] if isinstance(valor, str) and valor.strip() else None


_PARAM_NUMERO = {
    "type": "string",
    "description": "Número de la suscripción (p. ej. SUB-0001), solo si el cliente tiene varias y dijo cuál.",
}


def _proveedor_habilitado() -> Callable[[set[str]], Awaitable[bool]]:
    """Predicado de oferta: solo tenants con un proveedor de suscripciones activo.

    Los proveedores se leen del registro EN CADA REQUEST, no al registrar la skill:
    las skills del core se registran antes de que los packs se activen (al importar
    `core.main`, antes del lifespan), y un conjunto calculado ahí quedaba vacío para
    siempre en ese proceso, así que las `sub_*` no se ofrecían nunca.
    """

    async def _predicate(_connection_types: set[str]) -> bool:
        from core.agents.instalaciones_agente import packs_del_negocio

        try:
            provider_ids = set(subscription_registry.registered_provider_ids())
            if not provider_ids:
                return False
            return bool(await packs_del_negocio() & provider_ids)
        except Exception:
            return False

    return _predicate


# Smoke de test 2026-10-20 (chat web, «quiero cambiar mi plan»): el visitante no estaba ligado a la
# suscripción y el turno terminó sin salida. Sin verificar la identidad no se busca la suscripción
# de nadie por correo o documento (eso diría quién es suscriptor): se ofrecen las dos salidas.
SIN_SUSCRIPCION_HINT = (
    "Esta conversación no está ligada a una suscripción. Si el cliente dice que ya tiene una (por "
    "ejemplo, la contrató desde otro chat o número), no la busques ni le pidas datos para buscarla: "
    "ofrécele pasar con una persona del equipo que verifique su identidad (escalate_to_human) o, si "
    "prefiere, contratar un plan."
)


# El estado en palabras del cliente: el código interno (`trialing`, `pendiente_pago`) no se le dice al cliente
# (prueba de contratación en test, 2026-11-16: el cierre decía «Estado: trialing»).
ESTADO_PARA_EL_CLIENTE = {
    "pendiente_pago": "pendiente de pago",
    "trialing": "en período de prueba",
    "activa": "activa",
    "pausada": "pausada",
    "vencida": "vencida",
    "cancelada": "cancelada",
}


def _con_estado_para_el_cliente(resultado: dict[str, Any]) -> dict[str, Any]:
    texto = ESTADO_PARA_EL_CLIENTE.get(str(resultado.get("estado") or ""))
    return {**resultado, "estado_para_el_cliente": texto} if texto else resultado


def _view_como_resultado(view: SubscriptionView | None) -> dict[str, Any]:
    if view is None:
        return {
            "encontrado": False,
            "mensaje": "No tienes una suscripción activa.",
            "hint": SIN_SUSCRIPCION_HINT,
        }
    return _con_estado_para_el_cliente({"encontrado": True, **view})


class SubscriptionSkill(BaseSkill):
    name = "subscriptions"
    description = (
        "Gestión de la suscripción del cliente: consultar, cobrar el período con "
        "un link de pago, pausar, cancelar y cambiar de plan. Despacha al "
        "proveedor de suscripciones del negocio."
    )
    keywords: ClassVar[list[str]] = []  # siempre activa; el predicado filtra por negocio

    def get_tools(self) -> list[MCPTool]:
        """Tools del core: siempre disponibles, fuera del flujo (HU-FWK-01, ADR-0109). Las del
        procedimiento `cambiar_plan` (HU-AOS-08) no: ningún `flow.json` las nombra, así que el loop
        solo las ofrece cuando el motor las pone en la etapa de una tarea en foco."""
        return [
            t if t.name in SOLO_PROCEDIMIENTO else replace(t, always_available=True)
            for t in self._build_tools()
        ]

    def _build_tools(self) -> list[MCPTool]:
        predicate = _proveedor_habilitado()
        return [
            MCPTool(
                name="sub_consultar",
                description=(
                    "Consulta la suscripción del cliente: plan, estado, valor del período y "
                    "próximo cargo. Úsala cuando pregunte por su suscripción o mensualidad."
                ),
                parameters={"type": "object", "properties": {}, "required": []},
                handler=self.consultar,
                simular=sandbox_prueba.simular_consultar,
                connection_predicate=predicate,
                # Solo lee la suscripción y su próximo cargo (HU-AOS-19: puede responder consultas).
                solo_lectura=True,
                side_effect="read",
            ),
            MCPTool(
                name="sub_link_pago",
                description=(
                    "Genera el link/QR de pago del cargo del período pendiente de la "
                    "suscripción. Úsala cuando el cliente quiera pagar su mensualidad."
                ),
                parameters={"type": "object", "properties": {"numero_publico": _PARAM_NUMERO}, "required": []},
                handler=self.link_pago,
                side_effects=True,
                simular=sandbox_prueba.simular_link_pago,
                connection_predicate=predicate,
                side_effect="write",
            ),
            MCPTool(
                name="sub_pausar",
                description=(
                    "Pausa la suscripción del cliente (suspende cargos). Solo cuando lo "
                    "pida y confirme."
                ),
                parameters={"type": "object", "properties": {"numero_publico": _PARAM_NUMERO}, "required": []},
                handler=self.pausar,
                side_effects=True,
                simular=sandbox_prueba.simular_pausar,
                connection_predicate=predicate,
                side_effect="write",
            ),
            MCPTool(
                name="sub_cancelar",
                description=(
                    "Cancela la suscripción del cliente (fin del servicio). Solo cuando lo pida "
                    "explícitamente: la primera llamada no cancela, deja la pregunta pendiente; con "
                    "su sí, llamala otra vez."
                ),
                parameters={"type": "object", "properties": {"numero_publico": _PARAM_NUMERO}, "required": []},
                handler=self.cancelar,
                side_effects=True,
                simular=sandbox_prueba.simular_cancelar,
                connection_predicate=predicate,
                sensible=True,
                side_effect="irreversible",
            ),
            MCPTool(
                name="sub_cambiar_plan",
                description=(
                    "Cambia la suscripción del cliente a otro plan del catálogo. Pasá solo el SKU "
                    "del plan nuevo: el precio lo pone el sistema. Subir de plan genera un cobro "
                    "por la diferencia prorrateada (el plan cambia al pagarlo); bajar de plan queda "
                    "programado para el próximo período, sin reembolso. La primera llamada no lo "
                    "cambia, deja la pregunta pendiente; con su sí, llamala otra vez con el mismo SKU."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "plan_code": {
                            "type": "string",
                            "description": "SKU del plan nuevo, tal cual lo devolvió el catálogo (p. ej. PLAN-PREMIUM).",
                        },
                        "numero_publico": _PARAM_NUMERO,
                    },
                    "required": ["plan_code"],
                },
                handler=self.cambiar_plan,
                side_effects=True,
                simular=sandbox_prueba.simular_cambiar_plan,
                # Con el motor activo el cambio de plan va por el procedimiento (botón con el
                # monto del servidor): esta tool no se ofrece (HU-AOS-08). Sin la bandera, igual.
                connection_predicate=sin_motor_activo(predicate),
                sensible=True,
                side_effect="irreversible",
            ),
            MCPTool(
                name="sub_cotizar_cambio_plan",
                description=(
                    "Cotiza el cambio de la suscripción del cliente a otro plan del catálogo, sin "
                    "cambiar nada: precio del plan nuevo, tipo de cambio y monto a pagar hoy "
                    "(diferencia prorrateada). Pasá solo el SKU del plan nuevo."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "plan_code": {
                            "type": "string",
                            "description": "SKU del plan nuevo (p. ej. PLAN-PREMIUM).",
                        },
                        "codigo_promocion": {
                            "type": "string",
                            "description": "Código de promoción que dio el cliente (solo si lo dio).",
                        },
                    },
                    "required": ["plan_code"],
                },
                handler=self.cotizar_cambio_plan,
                solo_lectura=True,
                connection_predicate=solo_con_motor_activo(predicate),
                side_effect="read",
            ),
            MCPTool(
                name="sub_aplicar_cambio_plan",
                description=(
                    "Aplica el cambio de plan cotizado. Pasá el SKU y el monto_a_pagar EXACTO que "
                    "devolvió sub_cotizar_cambio_plan: si no coincide con el del sistema no se "
                    "aplica. Pide la confirmación del cliente antes de ejecutarse."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "plan_code": {"type": "string", "description": "SKU del plan nuevo."},
                        "monto_a_pagar": {
                            "type": "number",
                            "description": "monto_a_pagar de la cotización (0 si el cambio no cobra hoy).",
                        },
                        "codigo_promocion": {
                            "type": "string",
                            "description": "El mismo código que se usó al cotizar (si hubo).",
                        },
                    },
                    "required": ["plan_code", "monto_a_pagar"],
                },
                handler=self.aplicar_cambio_plan,
                side_effects=True,
                simular=sandbox_prueba.simular_aplicar_cambio_plan,
                connection_predicate=solo_con_motor_activo(predicate),
                side_effect="irreversible",
            ),
            *self._tools_de_inscripcion(solo_con_motor_activo(predicate)),
        ]

    def _tools_de_inscripcion(
        self, predicate: Callable[[set[str]], Awaitable[bool]]
    ) -> list[MCPTool]:
        """Planes e inscripción (SPEC-43, HU-SUB-29/34/37). Las cuatro solo existen con el motor activo. Cotizar,
        confirmar e inscribir son del procedimiento `contratar_plan` (el precio, el cliente y la periodicidad los pone
        el servidor, nunca el modelo); `sub_listar_planes` es una consulta de solo lectura que `get_tools()` deja
        `always_available` (ADR-0185)."""
        codigo = {
            "type": "string",
            "description": "SKU del plan, tal cual lo devolvió sub_listar_planes.",
        }
        promo = {
            "type": "string",
            "description": "Código de promoción que dijo el cliente (opcional).",
        }
        return [
            MCPTool(
                name="sub_listar_planes",
                description=(
                    "Lista los planes activos del negocio con su precio, periodicidad y lo que incluyen, o el "
                    "detalle de uno si pasás plan_code. Úsala cuando el cliente pregunte qué planes hay, cuánto "
                    "cuestan o qué incluyen. No crea nada ni inicia la contratación."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "plan_code": {"type": "string", "description": "SKU de un plan (opcional)."}
                    },
                    "required": [],
                },
                handler=self.listar_planes,
                connection_predicate=predicate,
                solo_lectura=True,
                side_effect="read",
            ),
            MCPTool(
                name="sub_cotizar_inscripcion",
                description=(
                    "Cotiza inscribir al cliente en un plan, sin crear nada: precio de lista, descuento de la "
                    "promoción si dio un código, total del primer cargo, precio del período siguiente, prueba, "
                    "si requiere pago y qué datos faltan pedirle."
                ),
                parameters={
                    "type": "object",
                    "properties": {"plan_code": codigo, "codigo_promocion": promo},
                    "required": ["plan_code"],
                },
                handler=self.cotizar_inscripcion,
                solo_lectura=True,
                connection_predicate=predicate,
                side_effect="read",
            ),
            MCPTool(
                name="sub_confirmar_inscripcion",
                description=(
                    "Registra que el cliente confirmó el resumen de la inscripción (plan, descuento y total). "
                    "Úsala SOLO cuando dijo que sí al total final. Pasá el monto_a_pagar EXACTO de "
                    "sub_cotizar_inscripcion: el servidor lo recalcula y, si no coincide, no confirma."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "plan_code": codigo,
                        "codigo_promocion": promo,
                        "monto_a_pagar": {
                            "type": "number",
                            "description": "Total del primer cargo de la cotización.",
                        },
                    },
                    "required": ["plan_code", "monto_a_pagar"],
                },
                handler=self.confirmar_inscripcion,
                side_effects=True,
                simular=sandbox_prueba.simular_confirmar_inscripcion,
                connection_predicate=predicate,
                side_effect="irreversible",
            ),
            MCPTool(
                name="sub_verificar_correo",
                description=(
                    "Verifica que el cliente controla su correo antes de inscribirlo. accion='enviar' con el email "
                    "que dio le manda un código de 6 dígitos; accion='confirmar' con el codigo que el cliente escribió "
                    "lo comprueba. El sistema no te muestra el código ni el correo ya verificado."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "accion": {"type": "string", "enum": ["enviar", "confirmar"]},
                        "email": {
                            "type": "string",
                            "description": "Correo del cliente (con accion='enviar').",
                        },
                        "codigo": {
                            "type": "string",
                            "description": "Los 6 dígitos que escribió el cliente (con accion='confirmar').",
                        },
                    },
                    "required": ["accion"],
                },
                handler=self.verificar_correo,
                side_effects=True,
                simular=sandbox_prueba.simular_verificar_correo,
                connection_predicate=predicate,
                side_effect="write",
            ),
            MCPTool(
                name="sub_inscribir",
                description=(
                    "Inscribe al cliente de la conversación en el plan, ya confirmado. El cliente, el precio y la "
                    "periodicidad los pone el sistema: pasá solo el SKU, los datos que dio y el monto_a_pagar "
                    "de la cotización. Con pago en línea devuelve el link de pago."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "plan_code": codigo,
                        "codigo_promocion": promo,
                        "monto_a_pagar": {
                            "type": "number",
                            "description": "Total del primer cargo de la cotización.",
                        },
                        "payment_method": {
                            "type": "string",
                            "enum": ["pago_en_linea", "transferencia"],
                            "description": "Cómo paga el cliente. Con un plan gratis no aplica.",
                        },
                        "customer_data": {
                            "type": "object",
                            "description": "Datos que dio el cliente (los que pidió sub_cotizar_inscripcion).",
                            "properties": {
                                "nombre": {"type": "string"},
                                "email": {"type": "string"},
                                "telefono": {"type": "string"},
                                "documento": {"type": "string"},
                                "negocio": {"type": "string", "description": "Nombre del negocio."},
                                "vertical": {"type": "string", "description": "Tipo de negocio."},
                                "acepta_terminos": {
                                    "type": "string",
                                    "description": "Token de terminos_pendientes, si el cliente aceptó.",
                                },
                            },
                        },
                    },
                    "required": ["plan_code", "monto_a_pagar", "customer_data"],
                },
                handler=self.inscribir,
                side_effects=True,
                simular=sandbox_prueba.simular_inscribir,
                connection_predicate=predicate,
                side_effect="write",
            ),
        ]

    # ------------------------------------------------------------ handlers
    async def consultar(self, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        cap = await _capability(ctx)
        suscripciones = await cap.list_for_customer(ctx.customer_id)
        activas = [s for s in suscripciones if s.get("estado") != "cancelada"]
        resultado = _view_como_resultado(activas[0] if activas else None)
        if len(activas) > 1:
            # HU-INMO-08: el cliente puede tener varias (un plan y un contrato): se le dicen todas, no solo la primera.
            resultado["suscripciones"] = [
                {
                    "numero_publico": s.get("numero_publico"),
                    "concepto": s.get("plan"),
                    "estado": s.get("estado"),
                    "valor_periodo": s.get("valor_periodo"),
                    "proximo_cargo": s.get("proximo_cargo"),
                }
                for s in activas
            ]
        return resultado

    async def link_pago(self, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        cap = await _capability(ctx)
        sub = await _suscripcion_del_cliente(ctx, numero_publico=_numero(arguments))
        if sub is None:
            return {"encontrado": False, "mensaje": "No tienes una suscripción activa."}
        link = await cap.charge_link(uuid.UUID(sub["subscription_id"]))
        resultado: dict[str, Any] = {"encontrado": True, "plan": sub.get("plan"), **link}
        if link.get("url"):
            # El link exacto lo adjunta el core (SafeRenderer), igual que el de un pedido:
            # si el modelo no copia la URL, el cliente igual la recibe (antes se quedaba
            # sin link; visto con los journeys de HU-SUB-12).
            from core.events.core_handlers import format_amount

            monto = format_amount(link.get("monto"), sub.get("moneda"))
            resultado["_safe_append"] = (
                f"💳 Puedes pagar {sub.get('plan') or 'tu suscripción'} ({link.get('periodo')}, {monto}) aquí: {link['url']}"
            )
        return resultado

    async def pausar(self, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        cap = await _capability(ctx)
        sub = await _suscripcion_del_cliente(ctx, gestionable=True, numero_publico=_numero(arguments))
        if sub is None:
            return {"encontrado": False, "mensaje": "No tienes una suscripción activa."}
        vista = await cap.pause(uuid.UUID(sub["subscription_id"]), actor="asistente")
        return {"encontrado": True, **vista}

    async def cancelar(self, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        cap = await _capability(ctx)
        sub = await _suscripcion_del_cliente(ctx, gestionable=True, numero_publico=_numero(arguments))
        if sub is None:
            return {"encontrado": False, "mensaje": "No tienes una suscripción activa."}
        vista = await cap.cancel(uuid.UUID(sub["subscription_id"]), actor="asistente")
        return {"encontrado": True, **vista}

    async def cambiar_plan(self, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        """Cambio de plan con el precio del CATÁLOGO del servidor (HU-SUB-07, ADR-0111).

        El LLM solo dice a qué plan (`plan_code`); precio, moneda y periodicidad salen del
        catálogo del negocio. El proveedor decide: upgrade → cargo por la diferencia
        prorrateada (el plan cambia al pagarlo), downgrade → programado al próximo período.
        """
        cap = await _capability(ctx)
        sub = await _suscripcion_del_cliente(ctx, gestionable=True, numero_publico=_numero(arguments))
        if sub is None:
            return {"encontrado": False, "mensaje": "No tienes una suscripción activa."}
        plan_id, plan = await plan_del_catalogo(cap, str(arguments.get("plan_code") or ""))
        vista = await cap.change_plan(uuid.UUID(sub["subscription_id"]), plan_id=plan_id, plan=plan)
        resultado: dict[str, Any] = {"encontrado": True, **vista}
        cargo = vista.get("cargo_cambio") or {}
        if cargo.get("link"):
            from core.events.core_handlers import format_amount

            resultado["_safe_append"] = (
                f"💳 Para pasar a {plan.get('nombre')} pagas la diferencia de "
                f"{format_amount(cargo.get('monto'), plan.get('moneda'))} aquí: {cargo['link']}"
            )
        elif vista.get("cambio") == "pendiente_pago":
            resultado["hint"] = (
                "El pago en línea no está disponible para este monto: ofrecé transferencia. "
                "El plan cambia cuando se confirme el pago."
            )
        return resultado

    # ------------------------------------------------- inscripción (SPEC-43, HU-SUB-29/34)
    async def listar_planes(self, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        cap = await _inscripcion(ctx)
        codigo = str(arguments.get("plan_code") or "").strip()
        if codigo:
            plan = await cap.plan_por_codigo(codigo)
            if plan is not None:
                return {"encontrado": True, "plan": _plan_para_el_modelo(plan)}
        planes = await cap.listar_planes(solo_activos=True)
        resultado = {
            "encontrado": bool(planes),
            "planes": [_plan_para_el_modelo(p) for p in planes],
        }
        if codigo:
            # Un código adivinado (p. ej. «free» por «PLAN-FREE») no corta la vuelta: va el catálogo y el
            # modelo elige con el plan_code real, sin otra llamada.
            resultado["codigo_no_encontrado"] = codigo[:100]
        return resultado

    async def cotizar_inscripcion(
        self, arguments: dict[str, Any], ctx: ToolContext
    ) -> dict[str, Any]:
        return await cotizacion_de_inscripcion(
            ctx, str(arguments.get("plan_code") or ""), arguments.get("codigo_promocion")
        )

    async def confirmar_inscripcion(
        self, arguments: dict[str, Any], ctx: ToolContext
    ) -> dict[str, Any]:
        """Gate determinístico antes de inscribir: recalcula la cotización en el servidor y compara el monto
        que el cliente confirmó. Devuelve el token de aceptación de términos del resumen (si lo hubo)."""
        cotizacion = await cotizacion_de_inscripcion(
            ctx, str(arguments.get("plan_code") or ""), arguments.get("codigo_promocion")
        )
        if not _mismo_monto(arguments.get("monto_a_pagar"), cotizacion["total_primer_cargo"]):
            raise SubscriptionError(
                "El monto confirmado no coincide con el total vigente del plan "
                f"{cotizacion['plan_code']}: llama sub_cotizar_inscripcion para ese plan y usa el monto_a_pagar que devuelva "
                "(no el de una cotización anterior, p. ej. de otro plan).",
                code="monto_distinto",
            )
        resultado: dict[str, Any] = {
            "plan_code": cotizacion["plan_code"],
            "confirmada": True,
            "total_primer_cargo": cotizacion["total_primer_cargo"],
            "monto_a_pagar": cotizacion["total_primer_cargo"],
        }
        token = await _token_de_terminos_aceptados(ctx)
        if token is not None:
            resultado["acepta_terminos"] = token
        return resultado

    async def verificar_correo(self, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        """ADR-0219: el estado, los cupos y el envío viven en `verificacion_correo`; esta tool solo despacha. El resultado
        es un código de estado: nunca el código ni el correo."""
        accion = str(arguments.get("accion") or "").strip()
        if accion == "enviar":
            resultado = await verificacion_correo.enviar(ctx.customer_id, arguments.get("email"))
        elif accion == "confirmar":
            resultado = await verificacion_correo.confirmar(
                ctx.customer_id, arguments.get("codigo")
            )
        else:
            return {"error": "accion debe ser 'enviar' o 'confirmar'."}
        return resultado.como_dict()

    async def inscribir(self, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        """El cliente sale de `ToolContext`, el monto de la cotización del servidor y la periodicidad del plan:
        el modelo solo manda el SKU, los datos y el monto que el cliente confirmó (se compara, no se usa)."""
        cap = await _inscripcion(ctx)
        monto = arguments.get("monto_a_pagar")
        if isinstance(monto, bool) or not isinstance(monto, int | float | str):
            raise SubscriptionError(
                "Falta el monto_a_pagar de la cotización.", code="monto_distinto"
            )
        datos = arguments.get("customer_data")
        datos = dict(datos) if isinstance(datos, dict) else {}
        acepta = datos.pop("acepta_terminos", None)
        terminos = {
            "acepta_terminos": acepta,
            "conversation_id": str(ctx.conversation_id),
            "canal": ctx.channel,
        }
        # Antes de cualquier otra cosa (incluida la copia a la ficha): un correo sin verificar no entra (ADR-0219 §7).
        await _exigir_correo_verificado(
            ctx, datos, str(arguments.get("plan_code") or ""), arguments.get("codigo_promocion")
        )
        await _guardar_en_perfil(ctx, datos)
        vista = await cap.inscribir(
            customer_id=ctx.customer_id,
            plan_code=str(arguments.get("plan_code") or ""),
            datos_alta={k: v for k, v in datos.items() if v not in (None, "")},
            origen="agente",
            metodo_pago=str(arguments.get("payment_method") or "pago_en_linea"),
            terminos=terminos,
            codigo_promocion=arguments.get("codigo_promocion"),
            monto_esperado=monto,
        )
        cargo = vista.get("cargo_inscripcion") or {}
        resultado: dict[str, Any] = {
            "subscription_id": vista.get("subscription_id"),
            "numero_publico": vista.get("numero_publico"),
            "plan": vista.get("plan"),
            "estado": vista.get("estado"),
            "estado_para_el_cliente": ESTADO_PARA_EL_CLIENTE.get(str(vista.get("estado") or "")),
            "inscripcion": vista.get("inscripcion"),
            "monto_a_pagar": float(cargo.get("monto") or 0),
            "link": cargo.get("link") or None,
        }
        if cargo.get("instrucciones_transferencia"):
            resultado["instrucciones_transferencia"] = cargo["instrucciones_transferencia"]
        if cargo.get("link"):
            from core.events.core_handlers import format_amount

            resultado["_safe_append"] = (
                f"💳 Para activar {vista.get('plan') or 'tu plan'} pagas "
                f"{format_amount(cargo.get('monto'), vista.get('moneda'))} aquí: {cargo['link']}"
            )
        elif cargo.get("datos_transferencia"):
            resultado["mensaje"] = sandbox_prueba.AVISO_TRANSFERENCIA
            resultado["_safe_append"] = str(cargo["datos_transferencia"])
        return resultado

    # ------------------------------------------------- procedimiento `cambiar_plan` (HU-AOS-08)
    async def cotizar_cambio_plan(
        self, arguments: dict[str, Any], ctx: ToolContext
    ) -> dict[str, Any]:
        return await cotizacion_del_cliente(
            ctx, str(arguments.get("plan_code") or ""), arguments.get("codigo_promocion")
        )

    async def aplicar_cambio_plan(
        self, arguments: dict[str, Any], ctx: ToolContext
    ) -> dict[str, Any]:
        """El monto confirmado se compara con el del servidor dentro de `change_plan` (misma
        transacción); nunca se usa como monto (adenda de ADR-0111)."""
        monto = arguments.get("monto_a_pagar")
        if isinstance(monto, bool) or not isinstance(monto, int | float | str):
            raise SubscriptionError(
                "Falta el monto_a_pagar de la cotización.", code="monto_distinto"
            )
        cap, sub, plan_id, plan = await _cambio_cotizable(
            ctx, str(arguments.get("plan_code") or "")
        )
        codigo = _codigo_de_promocion(arguments.get("codigo_promocion"))
        extra = {"codigo_promocion": codigo} if codigo else {}
        vista = await cap.change_plan(  # type: ignore[call-arg]
            uuid.UUID(sub["subscription_id"]),
            plan_id=plan_id,
            plan=plan,
            monto_esperado=monto,
            **extra,
        )
        cargo = vista.get("cargo_cambio") or {}
        resultado: dict[str, Any] = {
            "plan": plan.get("nombre"),
            "cambio": vista.get("cambio"),
            "monto_a_pagar": float(cargo.get("monto") or 0),
            "link_pago": cargo.get("link") or None,
            "proximo_cargo": vista.get("proximo_cargo"),
        }
        if cargo.get("link"):
            from core.events.core_handlers import format_amount

            resultado["_safe_append"] = (
                f"💳 Para pasar a {plan.get('nombre')} pagas la diferencia de "
                f"{format_amount(cargo.get('monto'), plan.get('moneda'))} aquí: {cargo['link']}"
            )
        elif vista.get("cambio") == "pendiente_pago":
            resultado["hint"] = (
                "El pago en línea no está disponible para este monto: ofrecé transferencia. "
                "El plan cambia cuando se confirme el pago."
            )
        return resultado


async def _cambio_cotizable(
    ctx: ToolContext, plan_code: str
) -> tuple[Any, SubscriptionView, str, PlanSnapshot]:
    """(proveedor, suscripción vigente, plan_id, plan) o `SubscriptionError`. Todo camino
    sin efecto termina en error: la tarea del procedimiento solo avanza con un resultado real."""
    cap = await _capability(ctx)
    if not soporta_cotizacion(cap):
        raise SubscriptionError(
            "Este proveedor de suscripciones no cotiza cambios de plan.", code="sin_cotizacion"
        )
    sub = await _suscripcion_del_cliente(ctx, gestionable=True)
    if sub is None:
        raise SubscriptionError(
            "El cliente no tiene una suscripción activa.", code="sin_suscripcion"
        )
    plan_id, plan = await plan_del_catalogo(cap, plan_code)
    return cap, sub, plan_id, plan


def _codigo_de_promocion(valor: Any) -> str | None:
    """El código que dijo el cliente, recortado; vacío es «no trajo código»."""
    return valor.strip()[:100] if isinstance(valor, str) and valor.strip() else None


async def cotizacion_del_cliente(
    ctx: ToolContext, plan_code: str, codigo_promocion: Any = None
) -> dict[str, Any]:
    """Cotización del cambio de la suscripción del cliente de la conversación al plan `plan_code`
    (sin efectos). La usan `sub_cotizar_cambio_plan` y el resolver `plan_destino` del
    procedimiento, así los dos dicen lo mismo. Lanza `SubscriptionError`."""
    cap, sub, plan_id, plan = await _cambio_cotizable(ctx, plan_code)
    cotizacion = await cotizar_cambio(
        cap,
        uuid.UUID(sub["subscription_id"]),
        plan_id=plan_id,
        plan=plan,
        codigo_promocion=_codigo_de_promocion(codigo_promocion),
    )
    return {"plan_code": str(plan.get("plan_code") or plan_code.strip()), **cotizacion}


# Tools que solo ofrece el motor de procedimientos (no son `always_available`). `sub_listar_planes` no está:
# es una consulta de solo lectura que el motor ofrece también sin tarea en foco (ADR-0185).
SOLO_PROCEDIMIENTO = frozenset(
    {
        "sub_cotizar_cambio_plan",
        "sub_aplicar_cambio_plan",
        "sub_cotizar_inscripcion",
        "sub_confirmar_inscripcion",
        "sub_verificar_correo",
        "sub_inscribir",
    }
)

CAMPOS_DEL_CLIENTE = ("nombre", "email", "telefono", "documento", "negocio", "vertical")


async def _inscripcion(ctx: ToolContext) -> SubscriptionCapability:
    """El proveedor del negocio. Planes e inscripción son parte del contrato v2 (ADR-0177)."""
    return await _capability(ctx)


def _plan_para_el_modelo(plan: PlanSnapshot) -> dict[str, Any]:
    """Lo que el modelo puede citar de un plan: sin ids internos."""
    return {
        "plan_code": plan.get("plan_code"),
        "nombre": plan.get("nombre"),
        "descripcion": plan.get("descripcion") or "",
        "precio": plan.get("precio"),
        "moneda": plan.get("moneda"),
        "periodicidad": plan.get("periodicidad"),
        "trial_dias": plan.get("trial_dias"),
        "entitlements": plan.get("entitlements") or {},
    }


def _mismo_monto(confirmado: Any, del_servidor: Any) -> bool:
    from decimal import Decimal, InvalidOperation

    if isinstance(confirmado, bool) or confirmado is None:
        return False
    try:
        return Decimal(str(confirmado)).quantize(Decimal("0.01")) == Decimal(
            str(del_servidor)
        ).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return False


async def cotizacion_de_inscripcion(
    ctx: ToolContext, plan_code: str, codigo_promocion: Any = None
) -> dict[str, Any]:
    """Cotización de inscribir al cliente de la conversación (sin efectos). La usan `sub_cotizar_inscripcion`,
    `sub_confirmar_inscripcion` y los resolvers del procedimiento: todos dicen lo mismo. Agrega `monto_a_pagar`
    (el dato que el cliente confirma) y un `pide_<campo>` por cada dato que el negocio exige."""
    cap = await _inscripcion(ctx)
    codigo = str(plan_code or "").strip()[:100]
    if not codigo:
        raise SubscriptionError("Falta el código del plan.", code="plan_invalido")
    texto = (
        str(codigo_promocion).strip()
        if isinstance(codigo_promocion, str) and codigo_promocion.strip()
        else None
    )
    cotizacion = dict(await cap.cotizar_inscripcion(codigo, texto, customer_id=ctx.customer_id))
    pedidos = set(cotizacion.get("datos_requeridos") or [])
    cotizacion["monto_a_pagar"] = cotizacion.get("total_primer_cargo")
    for campo in CAMPOS_DEL_CLIENTE:
        cotizacion[f"pide_{campo}"] = campo in pedidos
    # Lo calcula el servidor (no el modelo): solo un vendedor con la verificación encendida y un plan que pide correo.
    cotizacion["pide_verificar_correo"] = bool(
        cotizacion["pide_email"] and await verificacion_correo.aplica(get_current_tenant_id())
    )
    return cotizacion


async def _exigir_correo_verificado(
    ctx: ToolContext, datos: dict[str, Any], plan_code: str, codigo_promocion: Any = None
) -> None:
    """El candado de ADR-0219 §7. Solo en un vendedor y con la bandera encendida. Si `customer_data.email` trae valor,
    el cliente tiene que haberlo verificado (ese correo exacto); si el plan no pide correo, el correo sin verificar se
    descarta en vez de bloquear la inscripción. Sin Redis falla cerrado con `verificacion_no_disponible`."""
    tenant_id = get_current_tenant_id()
    crudo = str(datos.get("email") or "").strip()
    if not crudo or not await verificacion_correo.aplica(tenant_id):
        return
    correo = verificacion_correo.correo_exacto(crudo)
    try:
        if correo is not None and await verificacion_correo.esta_verificado(
            tenant_id, ctx.customer_id, correo
        ):
            return
    except verificacion_correo.VerificacionNoDisponible:
        raise SubscriptionError(
            "No se pudo comprobar la verificación del correo en este momento.",
            code="verificacion_no_disponible",
        ) from None
    cotizacion = await cotizacion_de_inscripcion(ctx, plan_code, codigo_promocion)
    if not cotizacion.get("pide_email"):
        datos.pop("email", None)
        return
    raise SubscriptionError(
        "El correo del cliente no está verificado: verifícalo con sub_verificar_correo antes de inscribir.",
        code="correo_sin_verificar",
    )


async def _token_de_terminos_aceptados(ctx: ToolContext) -> str | None:
    """Con el motor de procedimientos: el cliente aceptó los términos con el «Sí, confirmo» del resumen que los
    traía, así que `sub_confirmar_inscripcion` devuelve el token de esa aceptación (ADR-0125). Sin la bandera, sin
    vendedor o sin los tres documentos, None: nada cambia."""
    from core.kernel.oferta import motor_activo
    from core.provisioning.antiabuso import terminos_del_resumen

    if await motor_activo() is not True:
        return None
    terminos = await terminos_del_resumen(ctx.conversation_id, anotar=False)
    return terminos.token if terminos is not None else None


async def plan_del_catalogo(cap: SubscriptionCapability, codigo: str) -> tuple[str, PlanSnapshot]:
    """(plan_id, snapshot) del plan por código en el catálogo del proveedor del negocio (ADR-0111, ADR-0177)."""
    codigo = codigo.strip()[:100]
    if not codigo:
        raise SubscriptionError("Falta el código del plan nuevo.", code="plan_invalido")
    plan = await cap.plan_por_codigo(codigo)
    plan_id = str((plan or {}).get("plan_id") or "")
    if plan is None or not plan_id:
        # Sin repetir el código: lo escribió el modelo (y puede venir del mensaje del cliente).
        raise SubscriptionError(
            "Ese plan no está en el catálogo del negocio.", code="plan_no_encontrado"
        )
    return plan_id, plan
