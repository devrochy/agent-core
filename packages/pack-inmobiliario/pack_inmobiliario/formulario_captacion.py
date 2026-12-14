"""Formulario público de captación (HU-INMO-18, design.md «Formulario público de captación»).

`POST /api/pack/pack_inmobiliario/captaciones/{slug}` (multipart): un propietario envía su inmueble desde la página del
negocio, sin pasar por WhatsApp. Es una superficie pública, así que cada paso falla cerrado y ninguna respuesta devuelve
datos que ya existan:

1. Cupo por (slug, IP) y de slugs inexistentes por IP, en Redis (el mismo mecanismo del intake de leads).
2. El negocio sale SOLO del slug del path (`resolve_tenant_by_slug` vía `intake.resolver_negocio`: negocios activos). Un `tenant_id` o slug en el cuerpo
   se ignora. Pack deshabilitado, formulario apagado o sin Turnstile configurado = el mismo 404 que un slug que no existe
   (no se revela qué negocios tienen el pack; el motivo queda en el log).
3. `formulario_activo` en la configuración del negocio.
4. Autorización de datos marcada (si no, no se crea nada) y datos completos, validados por los mismos esquemas del chat.
5. Turnstile OBLIGATORIO: el secreto es el del widget del negocio (`lead_intake_turnstile`); sin secreto o sin
   `formulario_origenes` la ruta no abre (503). Valida `success`, `hostname` ∈ `formulario_origenes` y la acción.
6. El propietario es un `Customer` de canal `web` (nunca se fusiona con el de WhatsApp del mismo teléfono) y la
   autorización queda en `customer_consents` con origen `formulario`.
7. La captación nace `enviada`, canal `formulario`, con las fotos (los JPEG sin Exif, XMP ni IPTC; PNG y WebP pasan tal cual) bajo `<slug>/captaciones/<id>/`, los posibles
   duplicados y el asesor de la zona avisado, igual que por chat.

Siempre responde `{"ok": true}` en el éxito, también cuando el propietario ya existía o el envío se repitió.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from core import almacenamiento, consentimiento
from core.almacenamiento.perfiles import StorageInvalido
from core.datos_cliente import aviso as aviso_mod
from core.db.models import AppSettings, Customer
from core.db.session import get_session
from core.leads import config as config_leads
from core.leads import intake
from core.security import rate_limit, turnstile
from core.security.login_lockout import client_ip
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from pack_inmobiliario import captacion_chat, captaciones, zonas
from pack_inmobiliario.config import InmobiliarioConfig, config_del_negocio
from pack_inmobiliario.models import Captacion

log = get_logger(__name__)

router = APIRouter(prefix="/api/pack/pack_inmobiliario", tags=["pack_inmobiliario · captación pública"])

ACCION_TURNSTILE = "captacion_inmueble"
_RATE_LIMIT = 6
_RATE_WINDOW_S = 60
_RATE_KEY_PREFIX = "rl:inmo:captacion"
MAX_CUERPO_BYTES = 60 * 1024 * 1024
_NOMBRE_MAX = 120
_VERDADERO = frozenset({"1", "true", "on", "si", "sí", "yes"})
_CAMPOS_NUMERICOS = (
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
)
_CAMPOS_TEXTO = ("operacion", "tipo", "titulo", "descripcion", "direccion")


def _respuesta(codigo: str, estado: int) -> JSONResponse:
    return JSONResponse({"error": codigo}, status_code=estado)


# ------------------------------------------------------------------------------------------------ piezas puras
def quitar_exif_jpeg(datos: bytes) -> bytes:
    """El JPEG sin los segmentos APP1 (Exif y XMP) y APP13 (IPTC): ahí van el GPS y el modelo de la cámara. Otros formatos
    pasan igual.

    Un JPEG mal formado levanta `ValueError`: no se guarda algo que no se pudo limpiar."""
    if datos[:2] != b"\xff\xd8":
        return datos
    salida = bytearray(datos[:2])
    pos = 2
    while pos < len(datos):
        if datos[pos] != 0xFF or pos + 1 >= len(datos):
            raise ValueError("JPEG mal formado")
        marcador = datos[pos + 1]
        if marcador == 0xFF:  # relleno
            pos += 1
            continue
        if marcador == 0xDA:  # inicio de los datos de imagen: el resto no lleva segmentos
            salida += datos[pos:]
            return bytes(salida)
        if marcador == 0xD9 or 0xD0 <= marcador <= 0xD8 or marcador == 0x01:  # sin longitud
            salida += datos[pos : pos + 2]
            pos += 2
            continue
        if pos + 4 > len(datos):
            raise ValueError("JPEG mal formado")
        largo = int.from_bytes(datos[pos + 2 : pos + 4], "big")
        fin = pos + 2 + largo
        if largo < 2 or fin > len(datos):
            raise ValueError("JPEG mal formado")
        if marcador not in (0xE1, 0xED):
            salida += datos[pos:fin]
        pos = fin
    return bytes(salida)


def hostnames_permitidos(origenes: list[str]) -> list[str]:
    return [h for h in (turnstile.hostname_de(o) for o in origenes) if h]


def _numero(texto: str) -> float | None:
    limpio = texto.strip().replace(" ", "")
    if "," in limpio and "." not in limpio:
        limpio = limpio.replace(",", ".")
    try:
        return float(limpio)
    except ValueError:
        return None


def datos_del_formulario(campos: dict[str, str], config: InmobiliarioConfig) -> tuple[dict[str, Any], dict[str, str]]:
    """Convierte los campos de texto del formulario y los valida con los mismos esquemas del chat (`limpiar_datos`).

    Devuelve `(datos, invalidos)`. La ubicación NO va en `datos`: se valida aparte."""
    crudo: dict[str, Any] = {}
    for campo in _CAMPOS_TEXTO:
        if campos.get(campo, "").strip():
            crudo[campo] = campos[campo].strip()
    for campo in _CAMPOS_NUMERICOS:
        if campos.get(campo, "").strip():
            numero = _numero(campos[campo])
            crudo[campo] = numero if numero is not None else "inválido"
    if campos.get("caracteristicas", "").strip():
        crudo["caracteristicas"] = [c.strip() for c in campos["caracteristicas"].split(",") if c.strip()]
    return captacion_chat.limpiar_datos(crudo, config)


def ubicacion_del_formulario(campos: dict[str, str]) -> tuple[float, float] | None:
    lat, lng = _numero(campos.get("lat", "")), _numero(campos.get("lng", ""))
    if lat is None or lng is None or not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return lat, lng


def clave_idempotencia(contacto: str, datos: dict[str, Any]) -> str:
    """Derivada en el servidor (nunca de un valor del cliente): el mismo propietario reenviando el mismo inmueble no duplica."""
    base = "|".join(
        str(x)
        for x in (contacto.lower(), datos.get("operacion"), datos.get("tipo"), f"{datos['lat']:.5f}", f"{datos['lng']:.5f}")
    )
    return f"form:{hashlib.sha256(base.encode()).hexdigest()[:40]}"


# ------------------------------------------------------------------------------------------------ cupo
def _rate_key(slug: str, ip: str) -> str:
    return f"{_RATE_KEY_PREFIX}:{slug if intake.slug_valido(slug) else '_invalid'}:{ip}"


async def _con_cupo_agotado(slug: str, ip: str) -> bool:
    bucket = rate_limit.Bucket(_rate_key(slug, ip), _RATE_LIMIT, _RATE_WINDOW_S)
    return await rate_limit.hit(
        bucket,
        guards=(intake.cupo_de_fallos(ip),),
        known_key=intake.llave_de_slug_conocido(slug),
        name="inmo_captacion_publica",
    )


# ------------------------------------------------------------------------------------------------ escritura
async def _cliente_web(session: Any, tenant_id: uuid.UUID, contacto: str, nombre: str, telefono: str) -> Customer:
    """El `Customer` de canal web del contacto: se crea, y si ya existe se deja EXACTAMENTE como está (el formulario no
    verifica el teléfono ni el correo: quien los conozca no puede escribir sobre ese cliente)."""
    cliente = (
        await session.execute(
            select(Customer).where(
                Customer.tenant_id == tenant_id,
                Customer.channel == "web",
                func.lower(Customer.external_id) == contacto.lower(),
                Customer.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if cliente is None:
        cliente = Customer(
            tenant_id=tenant_id, channel="web", external_id=contacto, contact_phone=telefono or None, name=nombre
        )
        session.add(cliente)
        await session.flush()
    return cliente


async def _revoco(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> bool:
    fila = await consentimiento.ultima_fila(session, tenant_id, customer_id)
    return fila is not None and fila.estado == consentimiento.REVOCADO


async def _version_del_aviso(session: Any, tenant_id: uuid.UUID) -> str:
    behavior = (
        await session.execute(
            select(AppSettings.behavior_config).where(AppSettings.tenant_id == tenant_id, AppSettings.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    return aviso_mod.desde(behavior).version


async def _guardar(
    tenant_id: uuid.UUID,
    config: InmobiliarioConfig,
    *,
    contacto: str,
    telefono: str,
    nombre: str,
    datos: dict[str, Any],
    zona_id: uuid.UUID | None,
    fotos: list[tuple[bytes, str | None, str | None]],
) -> tuple[uuid.UUID, uuid.UUID] | None:
    """Crea el propietario, la autorización y la captación enviada. `(captacion_id, customer_id)`, o None si el envío ya
    existía (reintento). Si algo falla, las fotos ya copiadas se borran."""
    guardadas: list[str] = []
    slug = await _slug_seguro(tenant_id)
    try:
        async with get_session() as session:
            cliente = await _cliente_web(session, tenant_id, contacto, nombre, telefono)
            if await _revoco(session, tenant_id, cliente.id):
                # El formulario no verifica quién escribe: no se le vuelve a dar «otorgado» a quien lo retiró. Se responde
                # igual que siempre (no se revela que el contacto existe) y no se crea nada.
                log.info("captacion_formulario_contacto_revocado", tenant_id=str(tenant_id))
                return None
            captacion = Captacion(
                propietario_customer_id=cliente.id,
                canal="formulario",
                estado="enviada",
                datos=datos,
                idempotency_key=clave_idempotencia(contacto, datos),
                validaciones={"zona_id": str(zona_id) if zona_id else None},
            )
            try:
                async with session.begin_nested():
                    session.add(captacion)
                    await session.flush()
            except IntegrityError:
                return None  # el mismo envío ya llegó: no se duplica ni se avisa otra vez
            for contenido, mimetype, nombre_archivo in fotos:
                ref = almacenamiento.guardar(
                    "captacion",
                    contenido,
                    mimetype=mimetype,
                    tenant_slug=slug,
                    subcarpeta=str(captacion.id),
                    nombre=nombre_archivo,
                )
                guardadas.append(ref.key)
            captacion.fotos = guardadas
            captacion.validaciones = {
                **captacion.validaciones,
                "fotos": len(guardadas),
                "duplicado_de": await captaciones.posibles_duplicados(
                    session, datos, distancia_m=float(config.distancia_duplicado_m)
                ),
            }
            await consentimiento.registrar(
                session,
                tenant_id=tenant_id,
                customer_id=cliente.id,
                estado=consentimiento.OTORGADO,
                version=await _version_del_aviso(session, tenant_id),
                origen=consentimiento.ORIGEN_FORMULARIO,
                evidencia=f"captacion:{captacion.id}",
            )
            return captacion.id, cliente.id
    except Exception:
        carpeta = almacenamiento.carpeta_de("captacion", slug)
        for key in guardadas:
            almacenamiento.borrar(key, dentro_de=carpeta)
        raise


async def _slug_seguro(tenant_id: uuid.UUID) -> str:
    async with get_session() as session:
        return await captaciones._slug(session)


# ------------------------------------------------------------------------------------------------ ruta
async def recibir_captacion(slug: str, request: Request) -> JSONResponse:
    ip = client_ip(request)
    if await _con_cupo_agotado(slug, ip):
        return _respuesta("rate_limited", 429)
    try:
        largo = int(request.headers.get("content-length") or 0)
        if largo <= 0:
            return _respuesta("length_required", 411)  # sin largo declarado no se puede acotar lo que se vuelca a disco
        if largo > MAX_CUERPO_BYTES:
            return _respuesta("too_large", 413)
        formulario = await request.form()
    except Exception:
        return _respuesta("invalid_form", 400)
    campos = {k: v for k, v in formulario.items() if isinstance(v, str)}
    archivos = [f for f in formulario.getlist("fotos") if not isinstance(f, str)]

    tenant_id = await intake.resolver_negocio(slug, ip) if intake.slug_valido(slug) else None
    if tenant_id is None:
        return _respuesta("tenant_unknown", 404)

    async with tenant_scope(tenant_id):
        from pack_inmobiliario.relevo import PLUGIN_ID, _pack_habilitado

        if not await _pack_habilitado(tenant_id):
            log.info("captacion_formulario_pack_deshabilitado", plugin=PLUGIN_ID)
            return _respuesta("tenant_unknown", 404)
        config = await config_del_negocio()
        if not config.formulario_activo:
            log.info("captacion_formulario_inactivo")
            return _respuesta("tenant_unknown", 404)

        # Lo barato primero: nada de esto gasta el token de Turnstile ni toca la base.
        if campos.get("autorizacion", "").strip().lower() not in _VERDADERO:
            return _respuesta("autorizacion_requerida", 422)
        nombre = " ".join(campos.get("nombre", "").split())[:_NOMBRE_MAX]
        telefono = campos.get("telefono", "").strip()
        correo = campos.get("correo", "").strip().lower()
        contacto = telefono or correo
        if not nombre or not contacto or not intake.contacto_valido(correo, telefono):
            return _respuesta("validation", 422)
        datos, invalidos = datos_del_formulario(campos, config)
        punto = ubicacion_del_formulario(campos)
        if invalidos or punto is None:
            return _respuesta("validation", 422)
        if len(archivos) > config.fotos_maximas or len(archivos) < config.fotos_minimas:
            return _respuesta("validation", 422)
        datos.update(lat=punto[0], lng=punto[1], ubicacion_fuente="pin")
        borrador = Captacion(datos=datos, fotos=["x"] * len(archivos))
        if captacion_chat.faltantes(borrador, config):
            return _respuesta("validation", 422)

        # Turnstile obligatorio (a diferencia del intake de leads): sin secreto ni orígenes la ruta no abre.
        secreto = await _secreto_turnstile(tenant_id)
        hostnames = hostnames_permitidos(config.formulario_origenes)
        if not secreto or not hostnames:
            log.warning("captacion_formulario_sin_turnstile_u_origenes")
            return _respuesta("tenant_unknown", 404)
        token = campos.get("turnstile_token") or campos.get("cf-turnstile-response") or ""
        if not await turnstile.verificar(token, secreto, ip, hostnames=hostnames, action=ACCION_TURNSTILE):
            return _respuesta("turnstile_failed", 403)

        try:
            fotos = [await _leer_foto(f) for f in archivos]
        except (ValueError, StorageInvalido):
            return _respuesta("foto_invalida", 422)
        zona = await zonas.zona_de_punto(punto[0], punto[1])
        try:
            resultado = await _guardar(
                tenant_id,
                config,
                contacto=contacto,
                telefono=telefono,
                nombre=nombre,
                datos=datos,
                zona_id=zona.id if zona else None,
                fotos=fotos,
            )
        except StorageInvalido:
            return _respuesta("foto_invalida", 422)
        if resultado is not None:
            captacion_id, cliente_id = resultado
            await captacion_chat.asignar_asesor(cliente_id, captacion_id, zona.id if zona else None)
    log.info("captacion_formulario_ok", tenant_slug=slug)
    return JSONResponse({"ok": True})


async def _secreto_turnstile(tenant_id: uuid.UUID) -> str:
    config = await config_leads.cargar_del_negocio(tenant_id)
    return config.lead_intake_turnstile.get_secret_value() if config is not None else ""


async def _leer_foto(archivo: Any) -> tuple[bytes, str | None, str | None]:
    if archivo.size is None or archivo.size > almacenamiento.perfil("captacion").max_bytes:
        raise StorageInvalido("archivo_grande", "La foto pesa demasiado.")
    contenido = quitar_exif_jpeg(await archivo.read())
    return contenido, archivo.content_type, None


router.add_api_route("/captaciones/{slug}", recibir_captacion, methods=["POST"])
