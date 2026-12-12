"""Captación de inmuebles por conversación (HU-INMO-18, ADR-0156, ADR-0161).

El propietario le cuenta al asistente qué quiere publicar. El servidor arma un BORRADOR (`captaciones`, canal `whatsapp`)
con tres acciones: iniciar, actualizar y enviar. Lo que NUNCA pasa por el modelo:

- la ubicación: sale del lugar que el propietario confirmó en la conversación (`ubicacion.ubicacion_confirmada`, HU-INMO-12);
- las fotos: se copian de los mensajes entrantes de esta conversación (`messages.media_url`) a
  `<slug>/captaciones/<id>/`; el modelo no pasa llaves de archivo;
- la autorización de datos: vive en el core (`core.consentimiento`, propósito `tratamiento_datos`, versión del aviso; P-29).
  Sin ella, enviar no envía.

Enviar es una transición idempotente `borrador → enviada` (bajo `FOR UPDATE`): marca los posibles duplicados (mismo tipo a ≤
`distancia_duplicado_m`), abre la oportunidad de captación (HU-INMO-20, que elige al asesor de la zona), emite
y avisa al asesor por push (sin evento de dominio mientras nadie lo consuma). Aprobar o rechazar son del panel
(`captaciones.aprobar` / `rechazar`): el asistente no las ve.

Todo corre dentro de un `tenant_scope()` y bajo RLS; además cada consulta filtra por `tenant_id`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from core import almacenamiento, consentimiento
from core.almacenamiento.perfiles import StorageInvalido
from core.datos_cliente import aviso as aviso_mod
from core.datos_cliente import aviso_chat
from core.db.models import AppSettings, Message
from core.db.session import get_owned, get_session
from core.mcp.types import ToolContext
from core.shared.logger import get_logger
from pack_inmobiliario import captaciones, oportunidades, ubicacion
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.models import Captacion

log = get_logger(__name__)

TITULO_AVISO = "Nueva captación por validar"
CUERPO_AVISO = "Un propietario envió un inmueble. Revísalo en Captaciones: ubicación, fotos y posibles duplicados."
OPERACIONES = ("venta", "arriendo", "venta_arriendo")
# Lo único que el propietario dicta al asistente. La ubicación, las fotos, el estado, el asesor y los ids NO están aquí.
CAMPOS_DEL_PROPIETARIO = frozenset(
    {
        "operacion",
        "tipo",
        "precio_venta",
        "canon_mensual",
        "valor_administracion",
        "habitaciones",
        "banos",
        "area_construida_m2",
        "area_privada_m2",
        "estrato",
        "parqueaderos",
        "piso",
        "antiguedad_anios",
        "caracteristicas",
        "titulo",
        "descripcion",
        "direccion",
    }
)
_ENTEROS = {"habitaciones": (0, 50), "estrato": (1, 6), "parqueaderos": (0, 50), "piso": (-5, 200), "antiguedad_anios": (0, 200)}
_DECIMALES = {
    "precio_venta": (1, 10**12),
    "canon_mensual": (1, 10**10),
    "valor_administracion": (0, 10**9),
    "banos": (0, 50),
    "area_construida_m2": (1, 10**6),
    "area_privada_m2": (1, 10**6),
}
_TEXTOS = {"titulo": 120, "descripcion": 2000, "direccion": 200}


def _tenant() -> uuid.UUID:
    return captaciones._tenant()


# ------------------------------------------------------------------------------------------------ validación (pura)
def limpiar_datos(crudo: dict[str, Any], config: InmobiliarioConfig) -> tuple[dict[str, Any], dict[str, str]]:
    """`(validos, invalidos)`: solo pasan los campos del propietario con valor del tipo y rango correctos.

    Un campo desconocido se devuelve como inválido (se dice, no se ignora en silencio). `None` no se acepta: borrar un
    dato se hace con un valor nuevo, no con un null del modelo."""
    validos: dict[str, Any] = {}
    invalidos: dict[str, str] = {}
    for campo, valor in crudo.items():
        if campo not in CAMPOS_DEL_PROPIETARIO:
            invalidos[campo] = "campo no permitido"
        elif valor is None or isinstance(valor, bool):
            invalidos[campo] = "valor vacío o inválido"
        elif campo == "operacion":
            if str(valor) in OPERACIONES:
                validos[campo] = str(valor)
            else:
                invalidos[campo] = f"debe ser una de {list(OPERACIONES)}"
        elif campo == "tipo":
            tipo = str(valor).strip().lower()
            if tipo in config.tipos_inmueble:
                validos[campo] = tipo
            else:
                invalidos[campo] = f"debe ser uno de {config.tipos_inmueble}"
        elif campo == "caracteristicas":
            if isinstance(valor, list) and all(isinstance(c, str) for c in valor):
                fuera = sorted(set(valor) - set(config.caracteristicas))
                if fuera:
                    invalidos[campo] = f"fuera del vocabulario: {fuera}"
                else:
                    validos[campo] = sorted(set(valor))
            else:
                invalidos[campo] = "debe ser una lista de textos"
        elif campo in _TEXTOS:
            texto = " ".join(str(valor).split())
            if texto:
                validos[campo] = texto[: _TEXTOS[campo]]
            else:
                invalidos[campo] = "valor vacío o inválido"
        elif campo in _ENTEROS:
            minimo, maximo = _ENTEROS[campo]
            if isinstance(valor, (int, float)) and float(valor).is_integer() and minimo <= valor <= maximo:
                validos[campo] = int(valor)
            else:
                invalidos[campo] = f"entero entre {minimo} y {maximo}"
        else:
            minimo, maximo = _DECIMALES[campo]
            if isinstance(valor, (int, float)) and minimo <= valor <= maximo:
                validos[campo] = int(valor) if float(valor).is_integer() else round(float(valor), 2)
            else:
                invalidos[campo] = f"número entre {minimo} y {maximo}"
    return validos, invalidos


def faltantes(captacion: Captacion, config: InmobiliarioConfig) -> list[str]:
    """Lo que aún le falta a la captación para poder enviarse (nombres estables; el modelo los pregunta al propietario)."""
    datos = captacion.datos
    falta: list[str] = []
    operacion = datos.get("operacion")
    if not operacion:
        falta.append("operacion")
    if not datos.get("tipo"):
        falta.append("tipo")
    if datos.get("lat") is None or datos.get("lng") is None:
        falta.append("ubicacion")
    if operacion in ("venta", "venta_arriendo") and not datos.get("precio_venta"):
        falta.append("precio_venta")
    if operacion in ("arriendo", "venta_arriendo") and not datos.get("canon_mensual"):
        falta.append("canon_mensual")
    if not (datos.get("area_construida_m2") or datos.get("area_privada_m2")):
        falta.append("area")
    if len(captacion.fotos) < config.fotos_minimas:
        falta.append(f"fotos (mínimo {config.fotos_minimas}, van {len(captacion.fotos)})")
    return falta


def resumen_para_el_modelo(captacion: Captacion, config: InmobiliarioConfig) -> dict[str, Any]:
    """Lo que el modelo ve del borrador: los datos del inmueble, sin coordenadas, sin ids y sin llaves de archivo."""
    datos = {k: v for k, v in captacion.datos.items() if k in CAMPOS_DEL_PROPIETARIO or k == "barrio_texto"}
    return {
        "datos": datos,
        "ubicacion_confirmada": captacion.datos.get("lat") is not None,
        "fotos": len(captacion.fotos),
        "faltan": faltantes(captacion, config),
    }


# ------------------------------------------------------------------------------------------------ borrador
async def _del_cliente(
    session: Any, customer_id: uuid.UUID, *, estados: tuple[str, ...], bloquear: bool = False
) -> Captacion | None:
    consulta = (
        select(Captacion)
        .where(
            Captacion.tenant_id == _tenant(),
            Captacion.propietario_customer_id == customer_id,
            Captacion.estado.in_(estados),
            Captacion.deleted_at.is_(None),
        )
        .order_by(Captacion.created_at.desc())
        .limit(1)
    )
    if bloquear:
        consulta = consulta.with_for_update()
    return (await session.execute(consulta)).scalar_one_or_none()


async def iniciar(context: ToolContext, config: InmobiliarioConfig) -> dict[str, Any]:
    """Devuelve el borrador del propietario o lo crea (uno por propietario: único parcial). Repetir no duplica."""
    async with get_session() as session:
        captacion = await _del_cliente(session, context.customer_id, estados=("borrador",))
        creada = False
        if captacion is None:
            nueva = Captacion(
                propietario_customer_id=context.customer_id,
                canal="whatsapp",
                estado="borrador",
                datos={},
                idempotency_key=f"chat:{context.idempotency_key}",
            )
            try:
                async with session.begin_nested():
                    session.add(nueva)
                    await session.flush()
                captacion, creada = nueva, True
            except IntegrityError:
                # Carrera: otro turno creó el borrador o repitió esta misma llamada (clave de idempotencia).
                captacion = await _del_cliente(session, context.customer_id, estados=("borrador",))
                if captacion is None:
                    raise
        return {"estado": "borrador_creado" if creada else "borrador_existente", **resumen_para_el_modelo(captacion, config)}


class _UbicacionAproximada(Exception):
    """El lugar confirmado es un barrio o un punto de interés, no la ubicación del inmueble."""


async def _aplicar_ubicacion(captacion: Captacion, context: ToolContext) -> bool:
    """Copia al borrador el lugar que el propietario confirmó. Falso si no hay lugar confirmado en la conversación."""
    lugar = await ubicacion.ubicacion_confirmada(context)
    if lugar is None:
        return False
    if lugar.fuente not in ("pin", "geocodificador"):
        # Un barrio o un punto de interés no es el inmueble: se pide el pin o la dirección.
        raise _UbicacionAproximada
    datos = dict(captacion.datos)
    datos["lat"], datos["lng"] = lugar.lat, lugar.lng
    datos["ubicacion_fuente"] = lugar.fuente if lugar.fuente == "pin" else f"geocodificador:{lugar.proveedor or lugar.fuente}"
    datos["ubicacion_precision"] = lugar.precision or lugar.tipo
    datos["barrio_texto"] = lugar.zona_nombre or lugar.nombre
    captacion.datos = datos
    captacion.validaciones = {**captacion.validaciones, "zona_id": str(lugar.zona_id) if lugar.zona_id else None}
    return True


async def _fotos_recibidas(session: Any, captacion: Captacion, context: ToolContext, config: InmobiliarioConfig) -> int:
    """Copia al borrador las fotos que el propietario mandó en ESTA conversación y aún no están. Devuelve las nuevas."""
    slug = await captaciones._slug(session)
    ya = set(captacion.validaciones.get("fotos_origen", []))
    desde = captacion.created_at
    mensajes = (
        await session.execute(
            select(Message.media_url, Message.media_type)
            .where(
                Message.tenant_id == _tenant(),
                Message.conversation_id == context.conversation_id,
                Message.direction == "inbound",
                Message.deleted_at.is_(None),
                Message.media_url.is_not(None),
                Message.media_type.like("image/%"),
                Message.created_at >= desde,
            )
            .order_by(Message.created_at)
        )
    ).all()
    carpeta = almacenamiento.carpeta_de("media", slug)
    nuevas = 0
    guardadas = list(captacion.fotos)
    for key, mimetype in mensajes:
        if len(guardadas) >= config.fotos_maximas:
            break
        if key in ya or not almacenamiento.key_limpia(key):
            continue
        origen = almacenamiento.abrir(key, dentro_de=carpeta)
        if origen is None:
            continue
        try:
            ref = almacenamiento.guardar(
                "captacion",
                origen.read_bytes(),
                mimetype=mimetype,
                tenant_slug=slug,
                subcarpeta=str(captacion.id),
                nombre=None,
            )
        except (StorageInvalido, OSError):
            log.warning("captacion_foto_no_copiada", captacion_id=str(captacion.id), exc_info=True)
            continue
        guardadas.append(ref.key)
        ya.add(key)
        nuevas += 1
    if nuevas:
        captacion.fotos = guardadas
        captacion.validaciones = {**captacion.validaciones, "fotos_origen": sorted(ya)}
    return nuevas


async def actualizar(
    context: ToolContext,
    config: InmobiliarioConfig,
    crudo: dict[str, Any],
    *,
    usar_ubicacion_confirmada: bool = False,
    agregar_fotos_recibidas: bool = False,
) -> dict[str, Any]:
    """Aplica al borrador los datos del propietario, el lugar confirmado y las fotos recibidas. Devuelve lo que falta."""
    validos, invalidos = limpiar_datos(crudo, config)
    async with get_session() as session:
        captacion = await _del_cliente(session, context.customer_id, estados=("borrador",), bloquear=True)
        if captacion is None:
            return {"estado": "sin_borrador", "mensaje": "Primero inicia la captación; no hay un borrador abierto."}
        captacion.datos = {**captacion.datos, **validos}
        aproximada = False
        sin_ubicacion = False
        if usar_ubicacion_confirmada:
            try:
                sin_ubicacion = not await _aplicar_ubicacion(captacion, context)
            except _UbicacionAproximada:
                aproximada = True
        nuevas = await _fotos_recibidas(session, captacion, context, config) if agregar_fotos_recibidas else 0
        resultado: dict[str, Any] = {"estado": "actualizado", **resumen_para_el_modelo(captacion, config)}
        if invalidos:
            resultado["invalidos"] = invalidos
        if sin_ubicacion:
            resultado["ubicacion"] = (
                "El propietario aún no confirmó el lugar del inmueble: usa inmo_resolver_ubicacion con su ubicación "
                "compartida o su dirección y espera su elección."
            )
        if aproximada:
            resultado["ubicacion"] = (
                "El lugar confirmado es un barrio o un sitio de referencia, no el inmueble. Pídele que comparta la ubicación "
                "del inmueble desde WhatsApp (clip → Ubicación) o su dirección exacta."
            )
        if agregar_fotos_recibidas:
            resultado["fotos_nuevas"] = nuevas
        return resultado


# ------------------------------------------------------------------------------------------------ autorización
async def _aviso_vigente(session: Any) -> aviso_mod.Aviso:
    behavior = (
        await session.execute(
            select(AppSettings.behavior_config).where(AppSettings.tenant_id == _tenant(), AppSettings.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    return aviso_mod.desde(behavior)


async def _autorizacion(
    session: Any, context: ToolContext, config: InmobiliarioConfig, captacion: Captacion
) -> dict[str, Any] | None:
    """None si el propietario aceptó la versión vigente del aviso; si no, el resultado de la tool que explica por qué no.

    Falla cerrado: con el aviso apagado no hay forma de saber si aceptó, así que no se envía."""
    aviso = await _aviso_vigente(session)
    if not aviso.activo:
        return {
            "estado": "aviso_no_activo",
            "mensaje": "El negocio no tiene activo el aviso de tratamiento de datos, así que no se puede recibir la captación "
            "por aquí. Dile al propietario que un asesor lo contactará; no prometas que quedó registrada.",
        }
    fila = await consentimiento.ultima_fila(session, _tenant(), context.customer_id)
    estado = consentimiento.estado_de(fila, aviso.version)
    if estado == consentimiento.OTORGADO:
        return None
    if estado == consentimiento.REVOCADO:
        # Sin autorización no se conservan sus datos: el borrador se retira, con sus fotos y lo que ya había dicho.
        await _retirar_borrador(session, captacion)
        return {
            "estado": "sin_autorizacion",
            "mensaje": "El propietario no autorizó el tratamiento de sus datos, por eso la captación NO se envió. Explícaselo "
            "con respeto; solo un asesor puede retomarlo si cambia de opinión.",
        }
    await aviso_chat.mostrar_aviso_pendiente(session, _tenant(), context.conversation_id, context.customer_id, aviso)
    return {
        "estado": "sin_autorizacion",
        "pedir_autorizacion": True,
        "texto_para_el_cliente": f"{config.texto_captacion_aviso_datos}\n\n{aviso.texto}",
        "mensaje": "Todavía falta la autorización de datos: muéstrale al propietario EXACTAMENTE el texto_para_el_cliente. "
        "Cuando responda, registra su respuesta con responder_aviso_datos y vuelve a enviar. No envíes sin autorización.",
    }


async def _retirar_borrador(session: Any, captacion: Captacion) -> None:
    carpeta = almacenamiento.carpeta_de("captacion", await captaciones._slug(session))
    for key in captacion.fotos:
        almacenamiento.borrar(key, dentro_de=carpeta)
    captacion.fotos = []
    captacion.datos = {}
    captacion.validaciones = {}
    captacion.deleted_at = datetime.now(UTC)


# ------------------------------------------------------------------------------------------------ enviar
async def enviar(context: ToolContext, config: InmobiliarioConfig) -> dict[str, Any]:
    async with get_session() as session:
        captacion = await _del_cliente(session, context.customer_id, estados=("borrador", "enviada"), bloquear=True)
        if captacion is None:
            return {"estado": "sin_captacion", "mensaje": "No hay una captación en curso: inicia una con el propietario."}
        if captacion.estado == "enviada":
            return {
                "estado": "ya_enviada",
                "mensaje": "Esta captación ya se envió; un asesor la está revisando. No la envíes otra vez.",
            }
        falta = faltantes(captacion, config)
        if falta:
            return {"estado": "incompleta", "faltan": falta, "mensaje": "Pídele al propietario lo que falta antes de enviar."}
        rechazo = await _autorizacion(session, context, config, captacion)
        if rechazo is not None:
            return rechazo
        duplicados = await captaciones.posibles_duplicados(
            session, captacion.datos, distancia_m=float(config.distancia_duplicado_m)
        )
        validaciones = {**captacion.validaciones, "duplicado_de": duplicados, "fotos": len(captacion.fotos)}
        captacion.validaciones = validaciones
        captacion.estado = "enviada"
        captacion_id = captacion.id
        zona = validaciones.get("zona_id")
    asesor = await _asignar_asesor(context.customer_id, captacion_id, uuid.UUID(zona) if zona else None)
    return {
        "estado": "enviada",
        "posible_duplicado": bool(duplicados),
        "asesor_avisado": asesor is not None,
        "mensaje": "La captación quedó enviada y un asesor la revisará. Díselo al propietario sin dar plazos ni precios.",
    }


async def _asignar_asesor(customer_id: uuid.UUID, captacion_id: uuid.UUID, zona_id: uuid.UUID | None) -> uuid.UUID | None:
    """Abre la oportunidad de captación (elige al asesor de la zona), lo deja en la captación y le manda el push.

    Fuera de la transacción del envío: la captación ya quedó enviada y no se deshace si esto falla."""
    try:
        vista = await oportunidades.crear_oportunidad(customer_id, "captacion", zona_id=zona_id, actor="asistente")
        asesor = vista.asesor_admin_id
        if asesor is None:
            return None
        async with get_session() as session:
            captacion = await get_owned(session, Captacion, captacion_id)
            if captacion is not None and captacion.asesor_admin_id is None:
                captacion.asesor_admin_id = asesor
        from core.tasks.push_tasks import send_push_batch

        send_push_batch.delay(
            str(_tenant()),
            [str(asesor)],
            TITULO_AVISO,
            CUERPO_AVISO,
            {"type": "pack_inmobiliario.captacion", "captacionId": str(captacion_id)},
        )
        return asesor
    except Exception:
        log.warning("captacion_asesor_no_avisado", captacion_id=str(captacion_id), exc_info=True)
        return None
