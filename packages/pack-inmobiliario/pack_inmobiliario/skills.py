"""Habilidades del asistente de la vertical inmobiliaria.

HU-INMO-12 trae `inmo_resolver_ubicacion`: convierte lo que el cliente dice («cerca de Unicentro», «en Chapinero») en un
lugar CONFIRMADO por él. La búsqueda (HU-INMO-14) y la captación (HU-INMO-18) leen ese lugar del servidor con
`ubicacion.ubicacion_confirmada`; nunca pasa por el modelo.
"""

from __future__ import annotations

from typing import Any, ClassVar

from sqlalchemy.exc import IntegrityError

from core.mcp.types import BaseSkill, MCPTool, ToolContext
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario import cercanias, ubicacion

log = get_logger(__name__)

TOOL_RESOLVER_UBICACION = "inmo_resolver_ubicacion"
_MAX_TITULO = 24
_MAX_DESCRIPCION = 72
_ROTULO_TIPO = {
    "barrio": "Barrio",
    "localidad": "Localidad",
    "municipio": "Municipio",
    "sector": "Sector",
    "colegio": "Colegio",
    "universidad": "Universidad",
    "transporte_masivo": "Transporte",
    "supermercado": "Supermercado",
    "parque": "Parque",
    "hospital": "Hospital",
    "centro_comercial": "Centro comercial",
}


def _descripcion(c: ubicacion.Candidato) -> str:
    partes = [_ROTULO_TIPO.get(c.tipo or "", "")]
    if c.zona_nombre and c.zona_nombre != c.nombre:
        partes.append(c.zona_nombre)
    return " · ".join(p for p in partes if p)[:_MAX_DESCRIPCION]


def _para_el_modelo(candidatos: list[ubicacion.Candidato]) -> list[dict[str, Any]]:
    """Lo que el modelo ve de cada candidato: número, nombre y rótulo. Nunca coordenadas ni ids."""
    return [
        {"n": n, "nombre": c.nombre, "detalle": _descripcion(c) or None} for n, c in enumerate(candidatos, start=1)
    ]


async def _enviar_lista(context: ToolContext, candidatos: list[ubicacion.Candidato], config: Any) -> bool:
    """Manda la lista al cliente (ids opacos `ubi:N`; sin botones, WhatsApp web o ventana cerrada, sale numerada en texto)."""
    from core.gateway.sender import send_interactive_to_conversation

    filas = [
        {"id": f"{ubicacion.PREFIJO_FILA}{n}", "title": c.nombre[:_MAX_TITULO], "description": _descripcion(c)}
        for n, c in enumerate(candidatos, start=1)
    ]
    texto = config.texto_lista_lugares + "\n" + "\n".join(f"{n}. {c.nombre}" for n, c in enumerate(candidatos, start=1))
    try:
        return await send_interactive_to_conversation(
            context.conversation_id,
            {"type": "list", "body": config.texto_lista_lugares, "button": config.boton_lista_lugares, "rows": filas},
            fallback_text=texto,
            client_message_id=f"ubicacion:{context.idempotency_key}",
        )
    except IntegrityError as exc:
        # Dos llamadas con la misma clave a la vez: la otra ya encoló la lista.
        if "uq_messages_tenant_client_message_id" not in str(exc.orig):
            raise
        return True


async def resolver_ubicacion(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    if arguments.get("registrar_eleccion") is True:
        # La elección la lee el servidor del último mensaje del cliente; el modelo solo avisa que ya respondió.
        elegido = await ubicacion.confirmar(context)
        if elegido is None:
            return {
                "estado": "sin_eleccion",
                "mensaje": "El cliente aún no eligió uno de los lugares de la lista (o ya venció). Pídeselo; no elijas tú.",
            }
        return {"estado": ubicacion.ESTADO_CONFIRMADA, "lugar": elegido.nombre, "zona": elegido.zona_nombre}

    if arguments.get("usar_ubicacion_compartida") is True:
        resolucion = await ubicacion.resolver_pin(context)
        if resolucion.estado == ubicacion.ESTADO_CONFIRMADA:
            await ubicacion.guardar_confirmada(context, resolucion.candidatos[0])
            return {
                "estado": ubicacion.ESTADO_CONFIRMADA,
                "lugar": resolucion.candidatos[0].nombre,
                "zona": resolucion.candidatos[0].zona_nombre,
            }
        return {"estado": resolucion.estado, "mensaje": resolucion.mensaje}

    texto = str(arguments.get("texto") or "").strip()
    if not texto:
        return {"estado": ubicacion.ESTADO_NO_ENCONTRADA, "mensaje": "Pregúntale a qué lugar, barrio o dirección se refiere."}
    config = await cercanias.cargar_config(None)
    resolucion = await ubicacion.resolver_texto(
        texto[:200], ciudad=config.ciudad_por_defecto or None, conversacion=context.conversation_id
    )
    if resolucion.estado != ubicacion.ESTADO_POR_CONFIRMAR:
        return {"estado": resolucion.estado, "mensaje": resolucion.mensaje}
    await ubicacion.guardar_candidatos(context, resolucion.candidatos)
    enviada = await _enviar_lista(context, resolucion.candidatos, config)
    return {
        "estado": ubicacion.ESTADO_POR_CONFIRMAR,
        "candidatos": _para_el_modelo(resolucion.candidatos),
        "lista_enviada": enviada,
        "mensaje": (
            "Ya le mandé la lista: espera su elección y cuando responda, llámala con `registrar_eleccion` en true. No elijas tú."
            if enviada
            else "No pude mandar la lista: pregúntale cuál de los candidatos es (por número) y espera su respuesta."
        ),
    }


async def simular_resolver(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Prueba del panel: no se consulta el geocodificador ni se manda nada al cliente."""
    return {"estado": ubicacion.ESTADO_NO_DISPONIBLE, "mensaje": ubicacion.SIN_GEOCODIFICADOR, "simulado": True}


class UbicacionSkill(BaseSkill):
    name = "inmo_ubicacion"
    description = "Entiende el lugar que nombra el cliente y se lo confirma."
    keywords: ClassVar[list[str]] = []

    def get_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name=TOOL_RESOLVER_UBICACION,
                description=(
                    "Ubica un lugar que el cliente nombra («cerca de Unicentro», «en Chapinero») o su ubicación "
                    "compartida, y se lo confirma con una lista; tú nunca eliges el lugar. Cuando el cliente responde la lista, "
                    "llámala con `registrar_eleccion`. Si responde no_disponible, pide su ubicación o el barrio."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "texto": {"type": "string", "description": "El lugar, barrio o dirección tal como lo dijo el cliente."},
                        "usar_ubicacion_compartida": {
                            "type": "boolean",
                            "description": "true si dijo «cerca de mí» o «aquí» y ya compartió su ubicación.",
                        },
                        "registrar_eleccion": {
                            "type": "boolean",
                            "description": "true cuando el cliente ya respondió la lista de lugares; el servidor lee su elección.",
                        },
                    },
                },
                handler=resolver_ubicacion,
                side_effects=True,
                simular=simular_resolver,
                side_effect="write",
                # Solo lee el inventario y la geocodificación; el estado queda en Redis del servidor.
                always_available=False,
            )
        ]


# ------------------------------------------------------------------------------------------------ canon (HU-INMO-23)
TOOL_LINK_CANON = "inmo_link_canon"


async def link_canon(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Link de pago del canon del arrendatario que escribe.

    El cliente sale del servidor (`context.customer_id`), nunca de un argumento: solo se consideran los contratos vigentes
    cuyo arrendatario es esa persona. El monto y el link salen del cargo pendiente del proveedor de suscripciones
    (`charge_link`), no de lo que diga el modelo. Con varios contratos pide cuál, por el código del inmueble."""
    from core.events.core_handlers import format_amount
    from core.subscriptions import SubscriptionError, capability_del_negocio
    from pack_inmobiliario import contratos

    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        return {"estado": "sin_cobro", "mensaje": "No pude identificar el negocio; coordina con el equipo."}
    propios = await contratos.vigentes_del_cliente(context.customer_id)
    if not propios:
        return {"estado": "sin_contrato", "mensaje": "No tienes un contrato de arriendo vigente con nosotros."}
    codigo = str(arguments.get("codigo_inmueble") or "").strip().lower()
    elegidos = [(c, cod) for c, cod in propios if codigo and (cod or "").lower() == codigo]
    if not elegidos:
        if len(propios) > 1:
            # Nunca se toma uno por el cliente: se le pide que elija entre SUS inmuebles.
            return {
                "estado": "elegir_contrato",
                "opciones": [cod for _, cod in propios if cod],
                "mensaje": "Tiene más de un contrato de arriendo: pregúntale por el código del inmueble de cuál quiere pagar.",
            }
        elegidos = propios
    contrato, cod_inmueble = elegidos[0]
    try:
        capacidad = await capability_del_negocio(tenant_id)
        if capacidad is None or contrato.suscripcion_id is None:
            return {"estado": "sin_cobro", "mensaje": "El cobro del canon no está disponible; coordina con el equipo."}
        link = await capacidad.charge_link(contrato.suscripcion_id)
    except SubscriptionError as exc:
        if exc.code == "ya_pagado":
            return {"estado": "al_dia", "mensaje": "El canon del período ya está pago: no tiene nada pendiente."}
        return {"estado": "sin_link", **exc.as_result()}
    resultado: dict[str, Any] = {
        "estado": "link",
        "inmueble": cod_inmueble,
        "periodo": link.get("periodo"),
        "monto": link.get("monto"),
        "url": link.get("url"),
    }
    url = link.get("url")
    if url:
        monto = format_amount(link.get("monto"), contrato.moneda)
        # El link exacto lo adjunta el core (SafeRenderer): si el modelo no copia la URL, el cliente igual la recibe.
        resultado["_safe_append"] = (
            f"💳 Puedes pagar el canon de {cod_inmueble or 'tu inmueble'} ({link.get('periodo')}, {monto}) aquí: {url}"
        )
    return resultado


async def simular_link_canon(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Prueba del panel: no se consulta el cobro ni se genera ningún link."""
    return {"estado": "sin_cobro", "mensaje": "En la prueba no se generan links de pago.", "simulado": True}


class ArriendoSkill(BaseSkill):
    name = "inmo_arriendo"
    description = "Cobro del canon de arriendo del arrendatario."
    keywords: ClassVar[list[str]] = []

    def get_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name=TOOL_LINK_CANON,
                description=(
                    "Da al arrendatario el link para pagar el canon de su contrato de arriendo vigente. Úsala cuando "
                    "quiera pagar su arriendo o pida el link del canon. El monto y el link los pone el sistema; solo "
                    "ve los contratos del propio cliente. Si tiene varios, pregunta por el código del inmueble."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "codigo_inmueble": {
                            "type": "string",
                            "description": "Código del inmueble, solo cuando el cliente tiene más de un contrato.",
                        }
                    },
                },
                handler=link_canon,
                side_effects=True,
                simular=simular_link_canon,
                side_effect="write",
                always_available=False,
            )
        ]
