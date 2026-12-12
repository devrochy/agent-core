"""Herramientas de análisis de la vertical: entorno del barrio y tiempo de desplazamiento (HU-INMO-35, ADR-0162).

`inmo_entorno` e `inmo_desplazamiento` son de solo lectura y deterministas. Entran por el ÍNDICE de los inmuebles que el
asistente ya le mostró al cliente (el servidor guarda los ids; ver `desplazamiento.mostrados`) y nunca por un id, unas
coordenadas ni un texto del modelo. Las cifras salen en `_safe_append` (bloque del servidor); el resultado que ve el modelo no
lleva distancias, conteos ni minutos.

El destino lo confirma el cliente con `inmo_resolver_ubicacion` (esa herramienta no cambia); después `inmo_guardar_destino`
(la única que escribe, y solo estado de la conversación en Redis) toma ese lugar confirmado del SERVIDOR y lo guarda como
destino. Seguridad, ruido y calidad del aire no se califican (D-44): se ofrece hablar con el asesor.
"""

from __future__ import annotations

from typing import Any, ClassVar

from core.mcp.types import BaseSkill, MCPTool, ToolContext
from core.routing import RoutingError
from core.routing import disponible as ruteo_disponible
from core.shared.logger import get_logger
from pack_inmobiliario import cercanias, desplazamiento, entorno, ubicacion

log = get_logger(__name__)

TOOL_ENTORNO = "inmo_entorno"
TOOL_DESPLAZAMIENTO = "inmo_desplazamiento"
TOOL_GUARDAR_DESTINO = "inmo_guardar_destino"
TEMAS = ("entorno", "seguridad")
MODOS_TOOL = ("carro", "bici", "pie")
_AVISO_BLOQUE = (
    "El servidor ya agrega al final de tu respuesta el detalle con las cifras. Escribe solo una frase corta de entrada: "
    "no repitas ni inventes distancias, cantidades ni minutos."
)
_INDICES = {
    "type": "array",
    "items": {"type": "integer"},
    "description": "Los números que el cliente ve en la lista de inmuebles que le mostraste (1 es el primero).",
}


def _sin_cifras_ni_lugares(resultado: dict[str, Any]) -> dict[str, Any]:
    """Lo que se guarda en `audit_log` (tabla de solo inserción que `suprimir_titular` no toca): sin el bloque del servidor
    (minutos, distancias y lugares) ni los nombres de los destinos del cliente."""
    return {k: v for k, v in resultado.items() if k not in ("_safe_append", "destino", "destinos")}


def _con_bloque(texto: str, **resultado: Any) -> dict[str, Any]:
    return {**resultado, "bloque_enviado": True, "mensaje": _AVISO_BLOQUE, "_safe_append": texto}


async def _inmuebles_pedidos(
    arguments: dict[str, Any], context: ToolContext
) -> tuple[list[tuple[int, desplazamiento.InmuebleBasico]], dict[str, Any] | None]:
    """Los inmuebles de los índices pedidos (por defecto, los mostrados hasta el tope) o la respuesta de error."""
    lista = await desplazamiento.mostrados(context.conversation_id)
    if not lista:
        return [], {
            "estado": "sin_inmuebles_mostrados",
            "mensaje": "Aún no le has mostrado inmuebles al cliente. Búscalos primero y vuelve a llamar con el número que ve en la lista.",
        }
    pedidos = arguments.get("indices")
    if not pedidos:
        pedidos = list(range(1, min(len(lista), desplazamiento.MAX_INDICES) + 1))
    if not isinstance(pedidos, list):
        pedidos = [pedidos]
    ids, invalidos = desplazamiento.elegir_por_indice(pedidos, lista)
    if invalidos or not ids:
        return [], {
            "estado": "indice_no_mostrado",
            "mensaje": "Ese número no corresponde a un inmueble que le hayas mostrado al cliente en esta conversación. "
            "Búscalo primero y vuelve a llamar.",
        }
    if len(ids) > desplazamiento.MAX_INDICES:
        return [], {
            "estado": "demasiados_indices",
            "mensaje": f"Pide como máximo {desplazamiento.MAX_INDICES} inmuebles por consulta.",
        }
    basicos = await desplazamiento.inmuebles_basicos(ids)
    elegidos = [(lista.index(i) + 1, basicos[i]) for i in ids if i in basicos]
    if not elegidos:
        return [], {"estado": "indice_no_mostrado", "mensaje": "Esos inmuebles ya no están disponibles. Busca de nuevo."}
    return elegidos, None


def _para_el_modelo(elegidos: list[tuple[int, desplazamiento.InmuebleBasico]]) -> list[dict[str, Any]]:
    return [{"n": n, "inmueble": i.rotulo} for n, i in elegidos]


# ------------------------------------------------------------------------------------------------ inmo_entorno
async def entorno_del_barrio(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    config = await cercanias.cargar_config(None)
    if arguments.get("tema") == "seguridad":
        # Sin puntaje ni juicio de un barrio (D-44): texto fijo del negocio y el asesor.
        return _con_bloque(config.texto_seguridad, estado="sin_calificacion")
    categoria = arguments.get("categoria")
    if categoria is not None and categoria not in entorno.ROTULOS:
        return {"estado": "categoria_invalida", "mensaje": f"Las categorías son: {', '.join(entorno.ROTULOS)}."}
    elegidos, error = await _inmuebles_pedidos(arguments, context)
    if error:
        return error
    datos = await cercanias.cercanias_de([i.id for _, i in elegidos])
    return _con_bloque(
        entorno.bloque_entorno(elegidos, datos, config, categoria),
        estado="ok",
        inmuebles=_para_el_modelo(elegidos),
    )


# ------------------------------------------------------------------------------------------------ inmo_guardar_destino
async def guardar_destino(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Guarda como destino el lugar que el cliente acaba de confirmar. Solo guarda el nombre y la celda gruesa."""
    config = await cercanias.cargar_config(None)
    lugar = await ubicacion.ubicacion_confirmada(context)
    if lugar is None:
        return {
            "estado": "destino_pendiente",
            "mensaje": "El cliente aún no confirmó el lugar. Llama `inmo_resolver_ubicacion` con el sitio que dijo y espera "
            "su elección antes de guardarlo.",
        }
    try:
        n, destino = await desplazamiento.guardar_destino(
            context.conversation_id, lugar.nombre, lugar.lat, lugar.lng, config.max_destinos_por_conversacion
        )
    except desplazamiento.TopeDeDestinos:
        return {
            "estado": "tope_destinos",
            "destinos": await _destinos_para_el_modelo(context),
            "mensaje": f"El cliente ya confirmó {config.max_destinos_por_conversacion} destinos en esta conversación y no "
            "puedes agregar otro. Usa uno de esos con `destino_indice` o ofrécele hablar con el asesor.",
        }
    return {"estado": "guardado", "destino_indice": n, "destino": destino.nombre}


async def _destinos_para_el_modelo(context: ToolContext) -> list[dict[str, Any]]:
    return [
        {"n": n, "nombre": d.nombre}
        for n, d in enumerate(await desplazamiento.destinos_guardados(context.conversation_id), start=1)
    ]


# ------------------------------------------------------------------------------------------------ inmo_desplazamiento
async def _destino_pedido(
    arguments: dict[str, Any], context: ToolContext
) -> tuple[desplazamiento.Destino | None, dict[str, Any] | None]:
    """El destino al que se piden los tiempos (si hay uno solo, ese), o la respuesta que pide confirmarlo."""
    guardados = await desplazamiento.destinos_guardados(context.conversation_id)
    if not guardados:
        return None, {
            "estado": "destino_pendiente",
            "mensaje": "Pregúntale al cliente a dónde necesita llegar (trabajo, colegio…), confírmalo con "
            "`inmo_resolver_ubicacion` y guárdalo con `inmo_guardar_destino`.",
        }
    pedido = arguments.get("destino_indice")
    if pedido is None and len(guardados) == 1:
        pedido = 1
    try:
        n = int(pedido) if pedido is not None else 0
    except (TypeError, ValueError):
        n = 0
    if not 1 <= n <= len(guardados):
        return None, {
            "estado": "elegir_destino",
            "destinos": await _destinos_para_el_modelo(context),
            "mensaje": "Pregúntale a cuál de esos destinos se refiere y llama con `destino_indice`.",
        }
    return guardados[n - 1], None


async def desplazamiento_a_destino(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    config = await cercanias.cargar_config(None)
    modo = str(arguments.get("modo") or "carro")
    if modo not in MODOS_TOOL:
        return {"estado": "modo_invalido", "mensaje": f"Los modos son: {', '.join(MODOS_TOOL)}."}
    elegidos, error = await _inmuebles_pedidos(arguments, context)
    if error:
        return error
    destino, pendiente = await _destino_pedido(arguments, context)
    if pendiente:
        return pendiente
    assert destino is not None
    if not ruteo_disponible(modo):
        return _con_bloque(config.texto_ruteo_no_disponible, estado="no_disponible", modo=modo)
    try:
        tiempos = await desplazamiento.tiempos_a_destino([i for _, i in elegidos], destino, modo)
    except RoutingError as exc:
        log.warning("inmobiliario_desplazamiento_no_disponible", code=exc.code, modo=modo)
        return _con_bloque(config.texto_ruteo_no_disponible, estado="no_disponible", modo=modo)
    return _con_bloque(
        entorno.bloque_desplazamiento(elegidos, tiempos, destino, modo, config),
        estado="ok",
        modo=modo,
        destino=destino.nombre,
        inmuebles=_para_el_modelo(elegidos),
    )


class EntornoSkill(BaseSkill):
    name = "inmo_entorno"
    description = "Cuenta qué hay cerca de los inmuebles mostrados y cuánto se tarda al trabajo, al colegio o a otro destino."
    keywords: ClassVar[list[str]] = []

    def get_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name=TOOL_ENTORNO,
                description=(
                    "Dice qué hay cerca de los inmuebles que ya le mostraste al cliente (colegios, transporte, supermercados, "
                    "parques…). El servidor agrega el detalle con las cifras: no las repitas. Para transporte público, usa "
                    "categoria=transporte_masivo (solo hay la estación más cercana, no tiempos en bus). Si pregunta si el "
                    "barrio es seguro (o por ruido o calidad del aire), llama con tema=seguridad: no se califica un barrio."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "indices": _INDICES,
                        "categoria": {
                            "type": "string",
                            "enum": list(entorno.ROTULOS),
                            "description": "Solo ese tipo de lugar; por defecto, todos.",
                        },
                        "tema": {
                            "type": "string",
                            "enum": list(TEMAS),
                            "description": "`seguridad` para preguntas de seguridad, ruido o aire; por defecto, el entorno.",
                        },
                    },
                },
                handler=entorno_del_barrio,
                solo_lectura=True,
                resumen_de_auditoria=_sin_cifras_ni_lugares,
                side_effect="read",
                always_available=False,
            ),
            MCPTool(
                name=TOOL_DESPLAZAMIENTO,
                description=(
                    "Calcula cuánto se tarda desde los inmuebles mostrados hasta un destino del cliente (su trabajo, el colegio) "
                    "en carro, bici o a pie, sin tráfico en tiempo real. Antes hay que confirmar el destino con "
                    "`inmo_resolver_ubicacion` y guardarlo con `inmo_guardar_destino`. El servidor agrega las cifras: no las repitas."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "indices": _INDICES,
                        "modo": {"type": "string", "enum": list(MODOS_TOOL), "description": "Por defecto, carro."},
                        "destino_indice": {
                            "type": "integer",
                            "description": "Cuál de los destinos ya guardados (1, 2…) cuando hay más de uno.",
                        },
                    },
                },
                handler=desplazamiento_a_destino,
                solo_lectura=True,
                resumen_de_auditoria=_sin_cifras_ni_lugares,
                side_effect="read",
                always_available=False,
            ),
            MCPTool(
                name=TOOL_GUARDAR_DESTINO,
                description=(
                    "Guarda como destino el lugar que el cliente acaba de confirmar con `inmo_resolver_ubicacion` (su trabajo, "
                    "el colegio). Sin parámetros: el servidor toma el lugar confirmado."
                ),
                parameters={"type": "object", "properties": {}},
                handler=guardar_destino,
                # Solo guarda el destino en el estado de la conversación (Redis, con TTL); no escribe tablas del negocio.
                resumen_de_auditoria=_sin_cifras_ni_lugares,
                side_effect="write",
                always_available=False,
            ),
        ]
