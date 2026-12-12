"""Herramientas de análisis de la vertical: entorno del barrio, tiempo de desplazamiento (HU-INMO-35) y precio sugerido
por comparables (HU-INMO-33), ADR-0162.

`inmo_entorno` e `inmo_desplazamiento` son de solo lectura y deterministas. Entran por el ÍNDICE de los inmuebles que el
asistente ya le mostró al cliente (el servidor guarda los ids; ver `desplazamiento.mostrados`) y nunca por un id, unas
coordenadas ni un texto del modelo. Las cifras salen en `_safe_append` (bloque del servidor); el resultado que ve el modelo no
lleva distancias, conteos ni minutos.

El destino lo confirma el cliente con `inmo_resolver_ubicacion` (esa herramienta no cambia); después `inmo_guardar_destino`
(la única que escribe, y solo estado de la conversación en Redis) toma ese lugar confirmado del SERVIDOR y lo guarda como
destino. Seguridad, ruido y calidad del aire no se califican (D-44): se ofrece hablar con el asesor.

`inmo_precio_sugerido` (HU-INMO-33) no recibe argumentos: el servidor resuelve la captación en curso del cliente del turno.
Solo habla de precio si el negocio activó `mostrar_precio_sugerido_al_propietario`, y entonces entrega únicamente el rango, el
número de comparables y la confianza en el bloque del servidor, con el aviso «orientativo, no es un avalúo»: nunca la lista
de comparables ni precios de cierre. El detalle es solo del panel.
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from sqlalchemy import select

from core.db.session import get_session
from core.mcp.types import BaseSkill, MCPTool, ToolContext
from core.routing import RoutingError
from core.routing import disponible as ruteo_disponible
from core.shared.logger import get_logger
from pack_inmobiliario import cercanias, cma, comparar, desplazamiento, entorno, ficha, ubicacion
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.models import Captacion
from pack_inmobiliario.suprimir import clave_redis

log = get_logger(__name__)

TOOL_ENTORNO = "inmo_entorno"
TOOL_DESPLAZAMIENTO = "inmo_desplazamiento"
TOOL_GUARDAR_DESTINO = "inmo_guardar_destino"
TOOL_PRECIO_SUGERIDO = "inmo_precio_sugerido"
TOOL_COMPARAR = "inmo_comparar"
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


# ------------------------------------------------------------------------------------------------ inmo_comparar
def _indices_a_comparar(arguments: dict[str, Any]) -> list[object] | None:
    pedidos = arguments.get("indices")
    return pedidos if isinstance(pedidos, list) else None


async def comparar_inmuebles(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Compara 2 o 3 inmuebles de los que ya se le mostraron al cliente (HU-INMO-36). Todo el contenido es del servidor."""
    pedidos = _indices_a_comparar(arguments)
    if pedidos is None or not comparar.MIN_INDICES <= len(pedidos) <= comparar.MAX_INDICES:
        return {
            "estado": "indices_invalidos",
            "mensaje": f"Pide entre {comparar.MIN_INDICES} y {comparar.MAX_INDICES} números de la lista que el cliente ve.",
        }
    lista = await desplazamiento.mostrados(context.conversation_id)
    if not lista:
        return {
            "estado": "sin_inmuebles_mostrados",
            "mensaje": "Aún no le has mostrado inmuebles al cliente. Búscalos primero y vuelve a llamar con el número que ve en la lista.",
        }
    ids, invalidos = desplazamiento.elegir_por_indice(pedidos, lista)
    if invalidos or len(ids) != len(pedidos):
        return {
            "estado": "indice_no_mostrado",
            "mensaje": "Alguno de esos números no corresponde a un inmueble que le hayas mostrado al cliente en esta conversación "
            "(o está repetido). Búscalo primero y vuelve a llamar.",
        }
    cargadas = [(lista.index(i) + 1, await ficha.cargar(i)) for i in ids]
    fichas = [(n, f) for n, f in cargadas if f is not None]
    if len(fichas) != len(cargadas):
        return {
            "estado": "no_disponible",
            "mensaje": "Alguno de esos inmuebles ya no está publicado. Díselo al cliente sin dar ningún dato suyo y ofrécele "
            "comparar los demás o buscar otras opciones.",
        }
    categorias = arguments.get("categorias") or []
    if not isinstance(categorias, list) or any(c not in entorno.ROTULOS for c in categorias):
        return {"estado": "categoria_invalida", "mensaje": f"Las categorías son: {', '.join(entorno.ROTULOS)}."}
    modo = str(arguments.get("modo") or "carro")
    if modo not in MODOS_TOOL:
        return {"estado": "modo_invalido", "mensaje": f"Los modos son: {', '.join(MODOS_TOOL)}."}
    config = await cercanias.cargar_config(None)
    cerca = await cercanias.cercanias_de([f.id for _, f in fichas]) if categorias else {}

    # El tiempo solo entra si el cliente ya confirmó un destino (no se le pregunta aquí: eso lo hace `inmo_desplazamiento`).
    tiempos: dict[uuid.UUID, int | None] | None = None
    destino_nombre, ruteo_caido, extra = "", False, {}
    guardados = await desplazamiento.destinos_guardados(context.conversation_id)
    if guardados:
        destino, pendiente = await _destino_pedido(arguments, context)
        if destino is None:
            # Varios destinos sin elegir: la comparación sale sin tiempos; el modelo ofrece añadirlos con `destino_indice`.
            extra = {"destinos": pendiente["destinos"] if pendiente else []}
        elif not ruteo_disponible(modo):
            ruteo_caido = True
        else:
            destino_nombre = destino.nombre
            try:
                basicos = await desplazamiento.inmuebles_basicos([f.id for _, f in fichas])
                tiempos = await desplazamiento.tiempos_a_destino(
                    [basicos[f.id] for _, f in fichas if f.id in basicos], destino, modo
                )
            except RoutingError as exc:
                log.warning("inmobiliario_comparar_sin_ruteo", code=exc.code, modo=modo)
                tiempos, ruteo_caido = None, True
    operacion = comparar.operacion_comparada([f for _, f in fichas], str(arguments.get("operacion") or "") or None)
    bloque = comparar.bloque_comparacion(
        fichas, cerca, categorias, operacion, tiempos, destino_nombre, modo, config,
        tabla=context.channel == "web", ruteo_caido=ruteo_caido,
    )
    return _con_bloque(bloque, estado="ok", inmuebles=[{"n": n, "inmueble": f.titulo} for n, f in fichas], **extra)


class EntornoSkill(BaseSkill):
    name = "inmo_entorno"
    description = "Cuenta qué hay cerca de los inmuebles mostrados, cuánto se tarda a un destino y los compara lado a lado."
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
                name=TOOL_COMPARAR,
                description=(
                    "Compara 2 o 3 inmuebles que ya le mostraste al cliente, lado a lado: precio o canon, precio por m², "
                    "administración, área, habitaciones, baños, parqueaderos, estrato, lo que pidió que haya cerca y, si ya "
                    "confirmó un destino, el tiempo hasta él; el servidor calcula las diferencias. El servidor agrega la "
                    "comparación con todas las cifras: no las repitas, no restes ni elijas por el cliente."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "indices": {**_INDICES, "minItems": 2, "maxItems": 3},
                        "categorias": {
                            "type": "array",
                            "items": {"type": "string", "enum": list(entorno.ROTULOS)},
                            "description": "Solo los lugares cercanos que el cliente pidió comparar; si no pidió, no lo envíes.",
                        },
                        "operacion": {
                            "type": "string",
                            "enum": list(comparar.OPERACIONES),
                            "description": "Solo si algún inmueble está en venta y arriendo y el cliente dijo cuál le interesa.",
                        },
                        "modo": {"type": "string", "enum": list(MODOS_TOOL), "description": "Para el tiempo al destino; por defecto, carro."},
                        "destino_indice": {
                            "type": "integer",
                            "description": "Cuál de los destinos ya guardados (1, 2…) cuando hay más de uno.",
                        },
                    },
                    "required": ["indices"],
                },
                handler=comparar_inmuebles,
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


# ------------------------------------------------------------------------------------------------ inmo_precio_sugerido
class _Plantilla(dict[str, str]):
    def __missing__(self, clave: str) -> str:  # un marcador desconocido en el texto del negocio no tumba la respuesta
        return ""


def _linea_rango(r: cma.ResultadoCma, config: InmobiliarioConfig) -> str:
    from core.events.core_handlers import format_amount

    assert r.rango is not None
    bajo, medio, alto = r.rango
    try:
        return config.texto_cma_rango.format_map(
            _Plantilla(
                operacion="arriendo" if r.operacion == "arriendo" else "venta",
                bajo=format_amount(bajo, config.moneda),
                medio=format_amount(medio, config.moneda),
                alto=format_amount(alto, config.moneda),
                n=str(r.n_comparables),
                confianza=r.confianza or "",
            )
        )
    except (ValueError, IndexError):  # llaves mal cerradas en el texto del negocio
        return f"{format_amount(bajo, config.moneda)} a {format_amount(alto, config.moneda)}"


def bloque_precio_sugerido(resultados: list[cma.ResultadoCma], config: InmobiliarioConfig) -> str:
    """El bloque del servidor para el propietario: rango, número de comparables y confianza por operación, y el aviso.
    Nunca la lista de comparables ni precios de cierre."""
    lineas = [_linea_rango(r, config) if r.suficiente else config.texto_cma_sin_datos for r in resultados]
    return "\n".join([*lineas, config.texto_cma_aviso])


async def _captacion_del_cliente(customer_id: uuid.UUID) -> Captacion | None:
    """La captación en `borrador` o `enviada` más reciente del cliente del turno, bajo RLS (nunca por un id del modelo)."""
    async with get_session() as session:
        return (
            await session.execute(
                select(Captacion)
                .where(
                    Captacion.tenant_id == cma._tenant(),
                    Captacion.propietario_customer_id == customer_id,
                    Captacion.estado.in_(("borrador", "enviada")),
                    Captacion.deleted_at.is_(None),
                )
                .order_by(Captacion.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def _primera_vez(context: ToolContext) -> bool:
    """Un reintento de la misma llamada (misma `idempotency_key`) no registra el cálculo dos veces."""
    from core.memory.working import get_redis

    clave = clave_redis(cma._tenant(), context.conversation_id, f"cma_{context.idempotency_key}")
    return bool(await get_redis().set(clave, "1", ex=3600, nx=True))


async def _precio_sugerido(context: ToolContext, *, con_efectos: bool) -> dict[str, Any]:
    config = await cercanias.cargar_config(None)
    if not config.mostrar_precio_sugerido_al_propietario:
        return {
            "estado": "solo_asesor",
            "mensaje": "El negocio no comparte el precio sugerido por chat: lo revisa el asesor. No des ni insinúes ninguna cifra; "
            "dile que el asesor conversará el precio con él.",
        }
    captacion = await _captacion_del_cliente(context.customer_id)
    if captacion is None:
        return {
            "estado": "sin_captacion",
            "mensaje": "El cliente no tiene una captación en curso. Primero registra su inmueble; no inventes un precio.",
        }
    datos = {k: v for k, v in captacion.datos.items() if k in cma.CAMPOS_SUJETO}
    try:
        sujeto = cma.sujeto_de_datos(datos)
    except cma.CmaError as exc:
        return {
            "estado": exc.codigo,
            "mensaje": f"{exc} Pídeselos al cliente (tipo, área privada y ubicación confirmada); no estimes un precio sin ellos.",
        }
    operaciones = ("venta", "arriendo") if datos.get("operacion") == "venta_arriendo" else (str(datos.get("operacion") or ""),)
    if any(o not in cma.OPERACIONES for o in operaciones):
        return {"estado": "datos_incompletos", "mensaje": "Falta saber si el inmueble es para venta o para arriendo. Pregúntaselo."}
    registrar = con_efectos and await _primera_vez(context)
    resultados = [await cma.calcular(sujeto, o, config, captacion_id=captacion.id, registrar=registrar) for o in operaciones]
    con_rango = any(r.suficiente for r in resultados)
    return _con_bloque(
        bloque_precio_sugerido(resultados, config),
        estado="ok" if con_rango else "sin_datos_suficientes",
    )


async def precio_sugerido(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    return await _precio_sugerido(context, con_efectos=True)


async def simular_precio_sugerido(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Prueba del panel: calcula de verdad con el inventario del negocio (solo lee), pero no registra el cálculo."""
    return await _precio_sugerido(context, con_efectos=False)


class PrecioSugeridoSkill(BaseSkill):
    name = "inmo_precio_sugerido"
    description = "Da al propietario un rango orientativo de precio con inmuebles parecidos del negocio."
    keywords: ClassVar[list[str]] = []

    def get_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name=TOOL_PRECIO_SUGERIDO,
                description=(
                    "Cuando el propietario termina de registrar su inmueble, entrega el precio o canon sugerido: un rango "
                    "orientativo con inmuebles parecidos del negocio, que NO es un avalúo. Sin parámetros: el servidor toma la "
                    "captación en curso. El servidor agrega el rango con el aviso: no repitas ni inventes cifras. Si responde "
                    "solo_asesor, no hables de precio."
                ),
                parameters={"type": "object", "properties": {}},
                handler=precio_sugerido,
                side_effects=True,
                simular=simular_precio_sugerido,
                resumen_de_auditoria=_sin_cifras_ni_lugares,
                side_effect="write",  # registra el cálculo (append-only)
                always_available=False,
            )
        ]
