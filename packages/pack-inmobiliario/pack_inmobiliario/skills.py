"""Habilidades del asistente de la vertical inmobiliaria.

HU-INMO-14 trae `inmo_buscar`: busca inmuebles publicados con filtros duros y consultas geoespaciales (`busqueda.py`) y
manda los resultados como lista (ids opacos `inm:N`; los ids reales quedan en Redis, `inmuebles_mostrados`, para la ficha
de HU-INMO-17).

HU-INMO-12 trae `inmo_resolver_ubicacion`: convierte lo que el cliente dice («cerca de Unicentro», «en Chapinero») en un
lugar CONFIRMADO por él. La búsqueda (HU-INMO-14) y la captación (HU-INMO-18) leen ese lugar del servidor con
`ubicacion.ubicacion_confirmada`; nunca pasa por el modelo.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from typing import Any, ClassVar

from sqlalchemy.exc import IntegrityError

from core.datos_cliente.guardar import guardar as guardar_datos
from core.gateway.channels.capacidades import soporta_imagenes
from core.mcp.types import BaseSkill, MCPTool, ToolContext
from core.memory.facts import HechoInvalido, NamespaceNoConcedido
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario import (
    alertas,
    busqueda,
    cercanias,
    desplazamiento,
    ficha,
    perfil,
    recomendacion,
    ubicacion,
)
from pack_inmobiliario.suprimir import clave_redis

log = get_logger(__name__)

TOOL_RESOLVER_UBICACION = "inmo_resolver_ubicacion"
TOOL_BUSCAR = "inmo_buscar"
TOOL_FEEDBACK = "inmo_registrar_feedback"
TOOL_PERFIL = "inmo_perfil_actual"
TOOL_ALERTAS = "inmo_activar_alertas"
TOOL_VER_FICHA = "inmo_ver_ficha"
PREFIJO_INMUEBLE = "inm:"
MAX_MOSTRADOS = 100
TTL_MOSTRADOS_S = 86_400  # igual que la ubicación confirmada y la ventana de WhatsApp
_MAX_TITULO = 24
_MAX_DESCRIPCION = 72
_AVISO_FICHA = (
    "El servidor agrega al final de tu respuesta la ficha con las cifras. Escribe solo una frase corta de entrada: no repitas "
    "ni inventes precios, áreas, habitaciones ni distancias, y no des la dirección si no viene en `direccion`. No hay foto."
)
_AVISO_FICHA_CON_FOTO = _AVISO_FICHA.replace("No hay foto.", "El servidor también manda la foto de portada.")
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


# ------------------------------------------------------------------------------------------------ búsqueda (HU-INMO-14)
def _moneda(valor: Decimal | None) -> str:
    return recomendacion.moneda(valor)


def _precio_para_el_modelo(valor: Decimal | None) -> int | float | None:
    if valor is None:
        return None
    return int(valor) if valor == valor.to_integral_value() else float(valor)


def _fila_de_lista(n: int, i: busqueda.Inmueble, distancia: int | None) -> dict[str, str]:
    detalle = [_moneda(i.precio)]
    if i.habitaciones:
        detalle.append(f"{i.habitaciones} hab")
    if distancia is not None:
        detalle.append(f"~{distancia} m")
    titulo = i.titulo or (f"{i.tipo.capitalize()} en {i.barrio}" if i.barrio else i.tipo.capitalize())
    # El número va en el título: el cliente responde con el título de la fila y los títulos truncados se repiten.
    return {
        "id": f"{PREFIJO_INMUEBLE}{n}",
        "title": f"{n}. {titulo}"[:_MAX_TITULO],
        "description": " · ".join(d for d in detalle if d)[:_MAX_DESCRIPCION],
    }


async def _enviar_lista_inmuebles(context: ToolContext, filas: list[dict[str, str]], config: Any) -> bool:
    from core.gateway.sender import send_interactive_to_conversation

    texto = config.texto_lista_inmuebles + "\n" + "\n".join(f"{n}. {f['title']} ({f['description']})" for n, f in enumerate(filas, 1))
    try:
        return await send_interactive_to_conversation(
            context.conversation_id,
            {"type": "list", "body": config.texto_lista_inmuebles, "button": config.boton_lista_inmuebles, "rows": filas},
            fallback_text=texto,
            client_message_id=f"busqueda:{context.idempotency_key}",
        )
    except IntegrityError as exc:
        if "uq_messages_tenant_client_message_id" not in str(exc.orig):
            raise
        return True  # otra llamada con la misma clave ya encoló la lista


async def _enviar_lista_relajaciones(context: ToolContext, sugerencias: list[recomendacion.Sugerencia], config: Any) -> bool:
    """Los ajustes posibles cuando no hay resultados, con su conteo real (ids opacos `rel:<paso>`)."""
    from core.gateway.sender import send_interactive_to_conversation

    filas = [
        {"id": f"{recomendacion.PREFIJO_RELAJACION}{s.paso}", "title": s.rotulo[:_MAX_TITULO], "description": f"{s.conteo} opciones" if s.conteo != 1 else "1 opción"}
        for s in sugerencias
    ]
    texto = config.texto_lista_relajaciones + "\n" + "\n".join(f"{n}. {f['title']} ({f['description']})" for n, f in enumerate(filas, 1))
    try:
        return await send_interactive_to_conversation(
            context.conversation_id,
            {"type": "list", "body": config.texto_lista_relajaciones, "button": config.boton_lista_relajaciones, "rows": filas},
            fallback_text=texto,
            client_message_id=f"relajacion:{context.idempotency_key}",
        )
    except IntegrityError as exc:
        if "uq_messages_tenant_client_message_id" not in str(exc.orig):
            raise
        return True


def _relajaciones_registrables(resultado: recomendacion.Resultado) -> list[dict[str, Any]]:
    """Lo que queda en `busquedas.relajaciones`: los ajustes ofrecidos con su conteo y, si el cliente eligió uno, cuál."""
    ofrecidas = [{"paso": s.paso, "conteo": s.conteo} for s in resultado.sugerencias]
    if resultado.relajado is not None:
        ofrecidas.append({"paso": resultado.relajado.paso, "aplicada": True, "conteo": resultado.relajado.conteo})
    return ofrecidas


def _huella(filtros: busqueda.Filtros, punto: busqueda.Punto | None) -> str:
    import hashlib

    crudo = json.dumps(busqueda.parametros_registrables(filtros, punto), sort_keys=True, default=str)
    return hashlib.sha256(crudo.encode()).hexdigest()[:16]


async def _guardar_ofrecidas(context: ToolContext, huella: str, pasos: list[str]) -> None:
    """Los ajustes que el servidor ofreció para ESTA búsqueda (ADR-0165): solo uno de ellos, con los mismos filtros, se puede aplicar."""
    from core.memory.working import get_redis
    from core.shared.tenant import get_current_tenant_id

    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    await get_redis().set(
        clave_redis(tenant_id, context.conversation_id, "relajaciones_ofrecidas"), json.dumps({huella: pasos}), ex=TTL_MOSTRADOS_S
    )


async def _fue_ofrecido(context: ToolContext, huella: str, paso: str) -> bool:
    from core.memory.working import get_redis
    from core.shared.tenant import get_current_tenant_id

    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    crudo = await get_redis().get(clave_redis(tenant_id, context.conversation_id, "relajaciones_ofrecidas"))
    return paso in (json.loads(crudo) if crudo else {}).get(huella, [])


async def _numerar_mostrados(context: ToolContext, ids: list[uuid.UUID]) -> list[int]:
    """Número (`inm:N`) de cada inmueble mostrado, ACUMULADO en la conversación: la segunda búsqueda sigue en el 6 y un
    inmueble repetido conserva su número. Así el `inm:3` de una lista vieja de WhatsApp sigue apuntando al mismo inmueble.
    Los ids reales viven solo en Redis (HU-INMO-17 los lee de ahí); al llegar a `MAX_MOSTRADOS` se empieza de cero."""
    from core.memory.working import get_redis
    from core.shared.tenant import get_current_tenant_id

    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    redis = get_redis()
    clave = clave_redis(tenant_id, context.conversation_id, "inmuebles_mostrados")
    crudo = await redis.get(clave)
    previos: list[str] = json.loads(crudo) if crudo else []
    if len(previos) + len(ids) > MAX_MOSTRADOS:
        previos = []
    for i in ids:
        if str(i) not in previos:
            previos.append(str(i))
    await redis.set(clave, json.dumps(previos), ex=TTL_MOSTRADOS_S)
    return [previos.index(str(i)) + 1 for i in ids]


async def _dentro_del_tope(context: ToolContext, config: Any) -> bool:
    """Tope diario de búsquedas por conversación: moviendo el radio o el pin de a poco se podría reconstruir la dirección
    reservada de un inmueble (D-SPEC-28-8)."""
    from core.memory.working import get_redis
    from core.shared.tenant import get_current_tenant_id

    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    redis = get_redis()
    clave = clave_redis(tenant_id, context.conversation_id, "busquedas_dia")
    n = await redis.incr(clave)
    if n == 1:
        await redis.expire(clave, 86_400)
    return int(n) <= config.max_busquedas_por_conversacion_dia


async def _es_primera_vez(context: ToolContext) -> bool:
    """Reintentos de la misma llamada (misma `idempotency_key`) no registran la búsqueda dos veces."""
    from core.memory.working import get_redis
    from core.shared.tenant import get_current_tenant_id

    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    clave = clave_redis(tenant_id, context.conversation_id, f"busqueda_{context.idempotency_key}")
    return bool(await get_redis().set(clave, "1", ex=3600, nx=True))


async def _copiar_resumen_al_perfil(context: ToolContext, config: Any, operacion: str) -> None:
    """Una línea con lo que busca el cliente en su perfil (`customers.attributes`), por la puerta de los agentes: respeta los
    `writeNamespaces` del agente y el aviso de datos (HU-CRM-16). El perfil de búsqueda del pack ya quedó guardado y es la
    fuente: si no hay permiso o el dato no se admite, solo se omite la copia."""
    guardado = await perfil.activo(context.customer_id, config, operacion)
    if guardado is None:
        return
    try:
        await guardar_datos(
            context.customer_id,
            {perfil.CLAVE_RESUMEN_CLIENTE: perfil.resumen(guardado)},
            source="tool",
            concedidos=context.write_namespaces,
            agent_id=context.agent_id,
        )
    except NamespaceNoConcedido:
        log.info("inmo_perfil_resumen_no_concedido")
    except HechoInvalido:
        log.warning("inmo_perfil_resumen_no_admitido")
    except Exception as exc:
        log.warning("inmo_perfil_resumen_no_guardado", error=type(exc).__name__)


async def _buscar(arguments: dict[str, Any], context: ToolContext, *, con_efectos: bool) -> dict[str, Any]:
    config = await cercanias.cargar_config(None)
    punto: busqueda.Punto | None = None
    if arguments.get("usar_ubicacion_confirmada") is True:
        lugar = await ubicacion.ubicacion_confirmada(context)
        if lugar is None:
            return {
                "estado": "ubicacion_pendiente",
                "mensaje": "El cliente aún no confirmó un lugar. Llama `inmo_resolver_ubicacion` y espera su elección antes de buscar.",
            }
        punto = busqueda.Punto(lugar.lat, lugar.lng, lugar.zona_id, lugar.zona_nombre, lugar.contexto, lugar.fuente, lugar.nombre)
    try:
        filtros = busqueda.filtros_desde_argumentos(arguments, config, punto)
    except busqueda.FiltroInvalido as exc:
        return {"estado": "filtro_invalido", "mensaje": str(exc)}

    if con_efectos and not await _dentro_del_tope(context, config):
        return {
            "estado": "tope_diario",
            "mensaje": "Ya hiciste muchas búsquedas hoy en esta conversación. Ofrece pasar con un asesor o retomar mañana.",
        }
    relajar = str(arguments["relajar"]) if arguments.get("relajar") else None
    huella = _huella(filtros, punto)
    if relajar and con_efectos and not await _fue_ofrecido(context, huella, relajar):
        return {
            "estado": "relajacion_invalida",
            "mensaje": "Ese ajuste no se le ofreció al cliente para esta búsqueda (o cambiaron los filtros). Repite la búsqueda sin `relajar` con los mismos filtros.",
        }
    descartados = await recomendacion.descartados(context.customer_id)
    implicitas = await perfil.implicitas_de(context.customer_id, filtros.operacion, config)
    try:
        resultado = await recomendacion.recomendar(
            filtros, punto, config, excluir=descartados, relajar=relajar, implicitas=implicitas)
    except recomendacion.PasoNoAplicable as exc:
        return {"estado": "relajacion_invalida", "mensaje": str(exc)}
    recomendados = resultado.recomendados
    numeros = (
        await _numerar_mostrados(context, [r.inmueble.id for r in recomendados])
        if con_efectos and recomendados
        else list(range(1, len(recomendados) + 1))
    )
    vistos: list[dict[str, Any]] = []
    filas: list[dict[str, str]] = []
    for n, r in zip(numeros, recomendados, strict=True):
        i = r.inmueble
        distancia = cercanias.redondear_distancia(i.distancia_m)  # la exacta no sale de aquí
        vistos.append(
            {
                "n": n,
                "titulo": i.titulo,
                "tipo": i.tipo,
                "operacion": i.operacion,
                "precio": _precio_para_el_modelo(i.precio),
                "habitaciones": i.habitaciones,
                "banos": float(i.banos) if i.banos is not None else None,
                "area_m2": float(i.area_m2) if i.area_m2 is not None else None,
                "barrio": i.barrio,
                "caracteristicas": list(i.caracteristicas),
                "distancia_m": distancia,
                "sobre_presupuesto": True if r.sobre_presupuesto else None,
                "cercanias": r.cercanias or None,
                "razones": [x.texto for x in r.razones],
            }
        )
        filas.append(_fila_de_lista(n, i, distancia))
    vistos = [{k: v for k, v in d.items() if v is not None} for d in vistos]

    lista_enviada = False
    if con_efectos:
        if await _es_primera_vez(context):
            busqueda_id = await busqueda.registrar_busqueda(
                customer_id=context.customer_id,
                conversation_id=context.conversation_id,
                filtros=filtros,
                punto=punto,
                total=resultado.total,
                latencia_ms=resultado.latencia_ms,
                relajaciones=_relajaciones_registrables(resultado),
            )
            await recomendacion.registrar_recomendaciones(busqueda_id, recomendados)
            # El perfil recuerda lo que PIDIÓ (no lo relajado) para retomarlo cuando vuelva (HU-INMO-16).
            await perfil.guardar_desde_busqueda(context.customer_id, filtros, punto)
            await _copiar_resumen_al_perfil(context, config, filtros.operacion)
        if recomendados:
            lista_enviada = await _enviar_lista_inmuebles(context, filas, config)
        elif resultado.sugerencias:
            await _guardar_ofrecidas(context, huella, [s.paso for s in resultado.sugerencias])
            lista_enviada = await _enviar_lista_relajaciones(context, resultado.sugerencias, config)
    if not recomendados:
        sugerencias = [{"paso": s.paso, "opcion": s.rotulo, "opciones": s.conteo} for s in resultado.sugerencias]
        if not sugerencias:
            return {
                "estado": "sin_resultados",
                "cantidad_encontrados": 0,
                "mensaje": "Ningún inmueble publicado cumple todos los filtros y ningún ajuste da resultados. Dilo sin inventar opciones y pregunta qué quiere ajustar.",
            }
        return {
            "estado": "sin_resultados",
            "cantidad_encontrados": 0,
            "sugerencias": sugerencias,
            "lista_enviada": lista_enviada,
            "mensaje": (
                "Ningún inmueble cumple todo lo que pide. Dile los ajustes con SOLO estas cifras (cada uno con su cantidad de "
                "opciones) y que elija uno; nunca ofrezcas relajar lo que dijo que es indispensable. Cuando elija, llama otra "
                "vez con los mismos filtros y `relajar` con el `paso` de ese ajuste. "
                + ("Ya le mandé la lista de ajustes." if lista_enviada else "Menciónalos por su nombre.")
            ),
        }
    respuesta: dict[str, Any] = {
        "estado": "ok",
        "cantidad_encontrados": resultado.total,
        "mostrados": vistos,
        "radio_aplicado_m": filtros.radio_m if punto is not None and not filtros.por_zona else None,
        "lista_enviada": lista_enviada,
        "mensaje": (
            "Presenta estas opciones usando SOLO estos datos (precio, distancias aproximadas y las `razones`, que ya vienen "
            "redactadas por el servidor: di 2 o 3 por inmueble, sin añadir otras); no inventes otros inmuebles ni direcciones. "
            "Si alguna trae `sobre_presupuesto`, dile al cliente que pasa un poco de su presupuesto. "
            + ("Ya le mandé la lista para que elija una." if lista_enviada else "Menciónalas por su número.")
        ),
    }
    if resultado.relajado is not None:
        respuesta["ajuste_aplicado"] = {"paso": resultado.relajado.paso, "opcion": resultado.relajado.rotulo}
        respuesta["mensaje"] += " Antes de presentarlas dile qué ajuste se aplicó (`ajuste_aplicado.opcion`), porque no es exactamente lo que pidió."
    return respuesta


async def buscar_inmuebles(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    return await _buscar(arguments, context, con_efectos=True)


async def simular_buscar(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Prueba del panel: busca de verdad en el inventario del negocio (solo lee), pero no registra ni manda la lista."""
    return await _buscar(arguments, context, con_efectos=False)


async def _inmueble_mostrado(context: ToolContext, indice: int) -> uuid.UUID | None:
    """Inmueble real del número que el cliente ve (`inm:N`), de lo que el servidor le mostró en esta conversación."""
    from core.memory.working import get_redis
    from core.shared.tenant import get_current_tenant_id

    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    crudo = await get_redis().get(clave_redis(tenant_id, context.conversation_id, "inmuebles_mostrados"))
    mostrados: list[str] = json.loads(crudo) if crudo else []
    return uuid.UUID(mostrados[indice - 1]) if 1 <= indice <= len(mostrados) else None


async def registrar_feedback(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    feedback = str(arguments.get("feedback") or "")
    if feedback not in recomendacion.FEEDBACKS_CLIENTE:
        return {"estado": "feedback_invalido", "mensaje": "`feedback` es me_interesa o no_me_interesa."}
    try:
        indice = int(arguments.get("indice"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return {"estado": "indice_invalido", "mensaje": "Falta el número del inmueble que ve el cliente."}
    inmueble_id = await _inmueble_mostrado(context, indice)
    if inmueble_id is None:
        return {"estado": "no_mostrado", "mensaje": "Ese número no es de un inmueble que le hayas mostrado. No lo marques."}
    if not await recomendacion.registrar_feedback(context.customer_id, inmueble_id, feedback, arguments.get("motivo")):
        return {"estado": "no_mostrado", "mensaje": "Ese inmueble no está entre las recomendaciones de este cliente."}
    # El servidor aprende de lo que descarta (solo atributos del inmueble, con tope): pesa más en la próxima búsqueda.
    await perfil.aprender(context.customer_id, await cercanias.cargar_config(None))
    return {
        "estado": "ok",
        "mensaje": (
            "Anotado. Confírmaselo en una línea"
            + ("; no se lo volverás a mostrar." if feedback == "no_me_interesa" else ".")
        ),
    }


async def simular_feedback(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Prueba del panel: no se anota nada."""
    return {"estado": "ok", "simulado": True, "mensaje": "Prueba: no se guardó la reacción."}


async def perfil_actual(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    config = await cercanias.cargar_config(None)
    guardado = await perfil.activo(context.customer_id, config)
    if guardado is None:
        return {
            "estado": "sin_perfil",
            "mensaje": "Este cliente no tiene una búsqueda guardada. Pregúntale qué busca (arriendo o venta, tipo, presupuesto, zona).",
        }
    args = perfil.a_argumentos(guardado)
    lugar = perfil.candidato_de(guardado)
    if await ubicacion.ubicacion_confirmada(context) is not None:
        pass  # el cliente ya confirmó un lugar en esta conversación: manda ese, no el guardado
    elif lugar is not None:
        # El lugar vuelve del servidor (celda gruesa o zona), nunca por el modelo; `inmo_buscar` lo lee como confirmado.
        await ubicacion.guardar_confirmada(context, lugar)
    else:
        args.pop("usar_ubicacion_confirmada", None)
    return {
        "estado": "ok",
        "dias_sin_buscar": guardado.dias_sin_buscar(),
        "confirmacion": config.texto_confirmar_perfil.replace("{resumen}", perfil.resumen(guardado)),
        "argumentos_de_busqueda": args,
        "mensaje": (
            "Dile al cliente en UNA línea lo que tenías guardado (`confirmacion`) y espera que diga que sí o qué cambia. "
            "Con su sí, llama `inmo_buscar` con `argumentos_de_busqueda` tal cual; si cambia algo, solo ese dato."
        ),
    }


async def simular_perfil_actual(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Prueba del panel: no lee ni siembra nada del cliente sintético."""
    return {"estado": "sin_perfil", "simulado": True, "mensaje": "Prueba: no hay una búsqueda guardada que retomar."}


async def activar_alertas(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Prende o apaga las alertas del cliente (HU-INMO-22). La autorización para escribirle promociones NO se otorga aquí: es el
    consentimiento del core (`customer_consents`), que registra el equipo en la ficha del cliente o se revoca con «BAJA»."""
    activar = arguments.get("activar")
    if not isinstance(activar, bool):
        return {"estado": "argumento_invalido", "mensaje": "`activar` es true para prenderlas o false para apagarlas."}
    return await alertas.activar(context, await cercanias.cargar_config(None), activar=activar)


async def simular_activar_alertas(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Prueba del panel: no cambia el perfil del cliente sintético."""
    return {"estado": "desactivadas" if arguments.get("activar") is False else "activadas", "simulado": True, "mensaje": "Prueba: no se cambió nada."}


async def ver_ficha(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """La ficha de un inmueble de los que ya se le mostraron al cliente (HU-INMO-17): portada y bloque del servidor para el
    cliente; para el modelo, los hechos con los montos bajo las claves que verifica el core. Solo inmuebles PUBLICADOS."""
    lista = await desplazamiento.mostrados(context.conversation_id)
    if not lista:
        return {
            "estado": "sin_inmuebles_mostrados",
            "error": "sin_inmuebles_mostrados",  # `_ok` falso: no respalda «te envié la ficha»
            "mensaje": "Aún no le has mostrado inmuebles al cliente. Búscalos primero y vuelve a llamar con el número que ve en la lista.",
        }
    ids, _ = desplazamiento.elegir_por_indice([arguments.get("indice")], lista)
    if not ids:
        return {
            "estado": "indice_no_mostrado",
            "error": "indice_no_mostrado",
            "mensaje": "Ese número no corresponde a un inmueble que le hayas mostrado al cliente en esta conversación. "
            "Búscalo primero y vuelve a llamar.",
        }
    n = lista.index(ids[0]) + 1
    datos = await ficha.cargar(ids[0])
    if datos is None:
        return {
            "estado": "no_disponible",
            "error": "no_disponible",
            "mensaje": "Ese inmueble ya no está publicado. Díselo al cliente sin dar ningún dato suyo y ofrécele buscar otras opciones.",
        }
    config = await cercanias.cargar_config(None)
    con_direccion = await ficha.puede_ver_direccion(config, context.customer_id, datos.id)
    cerca = (await cercanias.cercanias_de([datos.id])).get(datos.id, {})
    # Web y correo no envían imágenes: adjuntarla haría fallar la burbuja que lleva la ficha.
    portada = ficha.url_portada(datos) if soporta_imagenes(context.channel) else None
    resultado: dict[str, Any] = {
        "estado": "ok",
        **ficha.para_el_modelo(n, datos, con_direccion=con_direccion, tiene_portada=portada is not None),
        "bloque_enviado": True,
        "mensaje": _AVISO_FICHA_CON_FOTO if portada else _AVISO_FICHA,
        "_safe_append": ficha.bloque_ficha(n, datos, cerca, config, con_direccion=con_direccion),
    }
    if portada:
        resultado["_image_url"] = portada
    return resultado


def _ficha_sin_bloque(resultado: dict[str, Any]) -> dict[str, Any]:
    """Lo que queda en `audit_log` (tabla de solo inserción que `suprimir_titular` no toca): sin el bloque del servidor, la URL
    firmada de la portada ni la dirección exacta."""
    return {k: v for k, v in resultado.items() if k not in ("_safe_append", "_image_url", "direccion")}


class BusquedaSkill(BaseSkill):
    name = "inmo_busqueda"
    description = "Busca inmuebles publicados por operación, precio, tipo, características y cercanía."
    keywords: ClassVar[list[str]] = []

    def get_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name=TOOL_BUSCAR,
                description=(
                    "Busca inmuebles PUBLICADOS del negocio. Exige la operación (arriendo o venta). Todos los filtros que mandes se "
                    "cumplen; lo que sea deseable (no obligatorio) va en `caracteristicas_deseables`. Para «cerca de X», «en el barrio Y» o «entre 1 y 3 km de mi oficina» primero ubica el lugar con "
                    "`inmo_resolver_ubicacion` y, cuando el cliente lo confirme, manda `usar_ubicacion_confirmada` en true; nunca "
                    "inventes coordenadas. Las distancias salen aproximadas y los precios y las razones de cada opción del servidor: no calcules "
                    "ni redondees tú. Si no hay resultados devuelve ajustes posibles con su conteo real."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "operacion": {"type": "string", "enum": ["arriendo", "venta"]},
                        "tipos": {"type": "array", "items": {"type": "string"}, "description": "Tipos de inmueble (apartamento, casa…)."},
                        "precio_min": {"type": "number", "description": "Canon mensual o precio de venta mínimo, en pesos."},
                        "precio_max": {"type": "number", "description": "Presupuesto máximo en pesos (canon mensual o precio de venta)."},
                        "habitaciones_min": {"type": "integer"},
                        "banos_min": {"type": "number"},
                        "area_min": {"type": "number", "description": "Área mínima en m²."},
                        "area_max": {"type": "number", "description": "Área máxima en m²."},
                        "caracteristicas": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Comodidades indispensables (por ejemplo mascotas, balcon, ascensor).",
                        },
                        "texto": {"type": "string", "description": "Palabras libres del título o la descripción (por ejemplo «vista a la montaña»)."},
                        "cercanias": {
                            "type": "object",
                            "description": "Distancia máxima en metros a cada categoría: colegio, universidad, transporte_masivo, supermercado, parque, hospital, centro_comercial.",
                            "additionalProperties": {"type": "integer"},
                        },
                        "caracteristicas_deseables": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Comodidades que le gustaría tener pero no son obligatorias: solo mejoran el orden, no descartan.",
                        },
                        "indispensables": {
                            "type": "array",
                            "items": {"type": "string", "enum": list(busqueda.INDISPENSABLES_VALIDOS)},
                            "description": "Lo que el cliente dijo que NO puede cambiar (por ejemplo habitaciones o presupuesto): nunca se ofrece relajarlo.",
                        },
                        "relajar": {
                            "type": "string",
                            "enum": list(recomendacion.PASOS),
                            "description": "Solo cuando el cliente eligió uno de los ajustes que te ofrecí tras una búsqueda sin resultados: el `paso` de ese ajuste.",
                        },
                        "usar_ubicacion_confirmada": {
                            "type": "boolean",
                            "description": "true para buscar en/alrededor del lugar que el cliente ya confirmó.",
                        },
                        "radio_m": {"type": "integer", "description": "Radio en metros alrededor del lugar confirmado («a menos de 1 km» = 1000)."},
                        "radio_min_m": {"type": "integer", "description": "Distancia mínima en metros («entre 1 y 3 km»: radio_min_m 1000, radio_m 3000)."},
                    },
                    "required": ["operacion"],
                },
                handler=buscar_inmuebles,
                side_effects=True,
                simular=simular_buscar,
                side_effect="write",  # registra la búsqueda del cliente (append-only)
                always_available=False,
            ),
            MCPTool(
                name=TOOL_PERFIL,
                description=(
                    "Lee lo que este cliente buscaba la última vez (su perfil de búsqueda guardado). Úsala cuando vuelve y pregunta "
                    "«¿tienes algo nuevo?» o «lo mismo de antes», o antes de empezar una búsqueda de un cliente que ya buscó. "
                    "Devuelve una línea de confirmación y los argumentos para `inmo_buscar`."
                ),
                parameters={"type": "object", "properties": {}},
                handler=perfil_actual,
                side_effects=True,
                simular=simular_perfil_actual,
                # Solo siembra el lugar guardado como ubicación confirmada de la conversación (Redis, con TTL).
                side_effect="write",
                always_available=False,
            ),
            MCPTool(
                name=TOOL_ALERTAS,
                description=(
                    "Activa o desactiva las alertas del cliente: avisarle por WhatsApp cuando se publique un inmueble que cumpla su "
                    "búsqueda guardada. Úsala SOLO cuando el cliente lo pida o acepte tu ofrecimiento (por ejemplo, tras una búsqueda "
                    "sin resultados), nunca por tu cuenta. Necesita una búsqueda guardada. Dile `confirmacion` tal cual; no prometas "
                    "frecuencia ni cantidad."
                ),
                parameters={
                    "type": "object",
                    "properties": {"activar": {"type": "boolean", "description": "true para activar las alertas; false para desactivarlas."}},
                    "required": ["activar"],
                },
                handler=activar_alertas,
                side_effects=True,
                simular=simular_activar_alertas,
                side_effect="write",  # prende o apaga `alertas_activas` del perfil del cliente
                always_available=False,
            ),
            MCPTool(
                name=TOOL_FEEDBACK,
                description=(
                    "Anota que al cliente «le interesa» o «no le interesa» un inmueble de los que le mostraste (por su número). "
                    "Úsala cuando lo diga con claridad («ese no», «me gusta el 2»). Lo que no le interesa no se le vuelve a mostrar."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "indice": {"type": "integer", "description": "El número del inmueble en la lista que ve el cliente."},
                        "feedback": {"type": "string", "enum": list(recomendacion.FEEDBACKS_CLIENTE)},
                        "motivo": {"type": "string", "description": "Por qué, en pocas palabras, solo si lo dijo («sin parqueadero»)."},
                    },
                    "required": ["indice", "feedback"],
                },
                handler=registrar_feedback,
                side_effects=True,
                simular=simular_feedback,
                side_effect="write",
                always_available=False,
            ),
            MCPTool(
                name=TOOL_VER_FICHA,
                description=(
                    "Muestra la ficha de un inmueble de los que ya le mostraste al cliente: portada, precio, área, habitaciones y "
                    "cercanías. Úsala cuando el cliente elija uno o pida «más información» de uno de la lista. El servidor manda la "
                    "foto y la ficha con las cifras: no las repitas. Cualquier precio, área o dato que digas después tiene que "
                    "salir de esta respuesta; si el cliente pide la dirección y no viene en `direccion`, no la des ni la adivines: dile lo que dice el aviso de la ficha."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "indice": {"type": "integer", "description": "El número del inmueble en la lista que ve el cliente (1 es el primero)."},
                    },
                    "required": ["indice"],
                },
                handler=ver_ficha,
                solo_lectura=True,
                resumen_de_auditoria=_ficha_sin_bloque,
                side_effect="read",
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
