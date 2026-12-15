"""Alta pública desde la landing (HU-UX-06, ADR-0215): «Comprar ahora» sin pasar por el agente de ventas.

Superficie pública bajo `/api/public/altas/{slug}`, autenticada como el intake de leads (`X-Intake-Secret` del
vendedor, Turnstile obligatorio). El `{slug}` es el del **negocio vendedor** (allowlist `PROVISIONING_SELLER_TENANTS`);
uno que no lo es responde 404 igual que uno inexistente.

Dos pasos, con el correo verificado ANTES de crear nada (ADR-0215 §2):

- `GET  /{slug}/planes`      Catálogo vigente, verticales y documentos legales para pintar el formulario.
- `POST /{slug}`             Valida, guarda la solicitud en Redis (24 h) bajo un token opaco y manda el correo de
                             confirmación. Responde **202 uniforme**: no mira clientes existentes (sin oráculo de cuentas).
- `POST /{slug}/confirmar`   `{token}` → consume el token (un solo uso), crea o reutiliza el cliente web del vendedor e
                             inscribe con `origen="landing"`. El antiabuso es el de siempre (ADR-0125): un Free por
                             persona, términos con la versión vigente y cupo por huella del correo.

Todo el cupo falla **cerrado** (sin Redis no hay alta). El correo de confirmación no lleva texto tecleado por el
usuario: serviría para phishing.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import smtplib
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from core.agents import instalaciones_agente
from core.config import get_settings
from core.db.models import Customer
from core.db.session import get_session
from core.gateway.email_templates import html_generico
from core.gateway.webhook_verify import constant_time_equal
from core.leads import config as config_leads
from core.leads.intake import _known_key, _miss_bucket, _resolver, _slug_valido, _verify_turnstile
from core.memory.working import get_redis
from core.provisioning import antiabuso, interruptor, legal
from core.provisioning.vendedores import es_vendedor
from core.referrals import atribucion
from core.security import rate_limit
from core.security.login_lockout import client_ip
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from core.subscriptions import SubscriptionError, subscription_registry

log = get_logger(__name__)

router = APIRouter(prefix="/api/public/altas", tags=["altas-publicas"])

_CLAVE_SOLICITUD = "alta_landing:solicitud"
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
_URL_RE = re.compile(
    r"(https?://|www\.|[a-z0-9-]+\.(com|co|net|org|io|site|app|me|ly)\b)", re.IGNORECASE
)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,128}")
_RATE_WINDOW_S = 3600
# Cupos de lectura y de confirmación por (slug, IP); los de solicitud salen de `core.config` (ALTA_LANDING_*).
_LECTURA_LIMITE = 120
_CONFIRMAR_LIMITE = 30
_MAX_BODY = 16 * 1024
_MAX_TURNSTILE = 2048


def _resp(status: int, error: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "error": error, **extra}, status_code=status)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _clave_solicitud(vendedor: uuid.UUID, token: str) -> str:
    """La clave lleva al vendedor: un token de otro vendedor no consume ni destruye la solicitud ajena."""
    return f"{_CLAVE_SOLICITUD}:{vendedor}:{_hash_token(token)}"


def _correo_enmascarado(email: str) -> str:
    local, _, dominio = email.partition("@")
    return f"{local[:1]}***@{dominio}"


# ----------------------------------------------------------------------------- cupos y autenticación
async def _redis_disponible() -> bool:
    try:
        await get_redis().ping()
    except RedisError:
        log.warning("alta_landing_sin_redis")
        return False
    return True


async def _cupo(clave: str, limite: int, ventana_s: int, *, ip: str, slug: str) -> bool:
    """True si se superó. El `guard` de slugs inexistentes por IP es el del intake de leads."""
    return await rate_limit.hit(
        rate_limit.Bucket(clave, limite, ventana_s),
        guards=(_miss_bucket(ip),),
        known_key=_known_key(slug),
        name="alta_landing",
        fail_closed=True,
    )


async def _vendedor_autenticado(
    slug: str, ip: str, x_intake_secret: str | None, *, exigir_secreto: bool = True
) -> tuple[uuid.UUID, Any] | JSONResponse:
    """(vendedor, config de Captar leads) o la respuesta de error. 404 si el slug no es de un vendedor."""
    tenant_id = await _resolver(slug, ip)
    if tenant_id is None or not await es_vendedor(tenant_id):
        return _resp(404, "tenant_unknown")
    async with tenant_scope(tenant_id):
        config = await config_leads.cargar_del_negocio(tenant_id)
    if config is None or not config.lead_intake_enabled:
        return _resp(403, "intake_disabled")
    if exigir_secreto:
        secreto = config.lead_intake_secret.get_secret_value()
        if not secreto:
            return _resp(503, "intake_not_configured")
        if not x_intake_secret or not constant_time_equal(x_intake_secret, secreto):
            return _resp(401, "unauthorized")
    return tenant_id, config


async def _capacidad(vendedor: uuid.UUID) -> Any | None:
    """El proveedor de suscripciones del vendedor (sin importar el pack). None si no tiene o es ambiguo."""
    try:
        async with tenant_scope(vendedor):
            return await subscription_registry.capability_for_tenant(vendedor)
    except Exception:
        log.warning("alta_landing_sin_proveedor", tenant_id=str(vendedor), exc_info=True)
        return None


def _verticales() -> list[dict[str, str]]:
    from core.presets import PresetError, list_presets

    try:
        return [{"id": p.id, "nombre": p.nombre} for p in list_presets() if p.ofrecer_en_alta]
    except PresetError:
        log.warning("alta_landing_verticales_no_disponibles", exc_info=True)
        return []


async def _documentos(vendedor: uuid.UUID) -> tuple[list[dict[str, str]], str | None]:
    """(documentos para aceptar, versión legal vigente). Sin los tres publicados, `([], None)`: el alta va a revisión."""
    vigentes = await legal.documentos_vigentes(vendedor)
    if legal.faltantes(vigentes):
        return [], None
    return [vigentes[tipo].para_aceptar() for tipo in legal.TIPOS], legal.version_legal(vigentes)


# ----------------------------------------------------------------------------- GET /planes
@router.get("/{slug}/planes")
async def planes(
    slug: str, request: Request, x_intake_secret: str | None = Header(default=None)
) -> JSONResponse:
    ip = client_ip(request)
    if not _slug_valido(slug):
        return _resp(404, "tenant_unknown")
    if not await _redis_disponible():
        return _resp(503, "alta_apagada")
    if await _cupo(f"rl:alta_landing_lectura:{slug}:{ip}", _LECTURA_LIMITE, 60, ip=ip, slug=slug):
        return _resp(429, "rate_limited")
    auth = await _vendedor_autenticado(slug, ip, x_intake_secret)
    if isinstance(auth, JSONResponse):
        return auth
    vendedor, _ = auth
    cap = await _capacidad(vendedor)
    if cap is None:
        return _resp(503, "alta_apagada")
    async with tenant_scope(vendedor):
        catalogo = await cap.listar_planes()
    documentos, version = await _documentos(vendedor)
    return JSONResponse(
        {
            "planes": [
                {
                    "plan_code": p.get("plan_code"),
                    "plan_plataforma": p.get("plan_plataforma"),
                    "nombre": p.get("nombre"),
                    "precio": p.get("precio", 0),
                    "moneda": p.get("moneda"),
                    "periodicidad": p.get("periodicidad"),
                    "trial_dias": p.get("trial_dias", 0),
                    "requiere_pago": float(p.get("precio") or 0) > 0,
                }
                for p in catalogo
            ],
            "verticales": _verticales(),
            "campos_requeridos": ["nombre", "email", "whatsapp", "negocio"],
            "documentos": documentos,
            "version_legal": version,
        }
    )


# ----------------------------------------------------------------------------- POST (solicitar)
def _texto(valor: Any, limite: int) -> str:
    """Solo texto o números: un dict o una lista no se convierten en texto. Sin caracteres de control (un NUL rompe
    Postgres) y con los espacios colapsados."""
    if not isinstance(valor, str | int) or isinstance(valor, bool):
        return ""
    limpio = "".join(c for c in str(valor) if c.isprintable() or c.isspace())
    return " ".join(limpio.split())[:limite]


def _validar(body: dict[str, Any]) -> tuple[dict[str, str], str | None]:
    """(datos limpios, campo inválido). El servidor decide: nada de lo que llega se usa tal cual."""
    nombre = _texto(body.get("nombre"), 120)
    email = _texto(body.get("email"), 254).lower()
    whatsapp = _texto(body.get("whatsapp"), 40)
    negocio = _texto(body.get("negocio"), 120)
    vertical = _texto(body.get("vertical"), 60)
    descripcion = _texto(body.get("descripcion"), 500)
    plan_code = _texto(body.get("plan_code"), 100)
    if len(nombre) < 2:
        return {}, "nombre"
    if not _EMAIL_RE.fullmatch(email) or antiabuso.dominio_desechable(email):
        return {}, "email"
    if antiabuso.normalizar_telefono(whatsapp) is None:
        return {}, "whatsapp"
    if not negocio or _URL_RE.search(negocio):
        return {}, "negocio"
    # El tipo de negocio es opcional (HU-UX-06 mejora): sin él no se aplica preset y el alta sigue igual.
    if vertical and vertical not in {v["id"] for v in _verticales()}:
        return {}, "vertical"
    # Opcional en el servidor para no romper la landing anterior (que aún manda `vertical` y no la descripción);
    # el formulario nuevo la exige. Si llega, que diga algo.
    if descripcion and len(descripcion) < 10:
        return {}, "descripcion"
    if not plan_code:
        return {}, "plan_code"
    return {
        "nombre": nombre,
        "email": email,
        "telefono": whatsapp,
        "negocio": negocio,
        "vertical": vertical,
        "descripcion": descripcion,
        "plan_code": plan_code,
    }, None


def _cuerpo_del_correo(url: str) -> tuple[str, str]:
    asunto = "Confirma tu correo para crear tu cuenta en SolversHub"
    cuerpo = (
        "Recibimos una solicitud para crear una cuenta en SolversHub con este correo.\n\n"
        f"Para continuar, abre este enlace y pulsa «Confirmar»:\n{url}\n\n"
        "El enlace vence en 24 horas y sirve una sola vez. Si no fuiste tú, ignora este mensaje: no se creará nada."
    )
    return asunto, cuerpo


@router.post("/{slug}")
async def solicitar(
    slug: str, request: Request, x_intake_secret: str | None = Header(default=None)
) -> JSONResponse:
    from core.gateway.system_email import send_system_email

    ip = client_ip(request)
    if not _slug_valido(slug):
        return _resp(404, "tenant_unknown")
    if not await _redis_disponible():
        return _resp(503, "alta_apagada")
    ajustes = get_settings()
    if await _cupo(
        f"rl:alta_landing_ip:{slug}:{ip}",
        ajustes.alta_landing_por_ip_hora,
        _RATE_WINDOW_S,
        ip=ip,
        slug=slug,
    ):
        return _resp(429, "rate_limited")
    if int(request.headers.get("content-length") or 0) > _MAX_BODY:
        return _resp(413, "payload_too_large")
    try:
        body: dict[str, Any] = await request.json()
    except Exception:
        return _resp(400, "invalid_json")
    if not isinstance(body, dict):
        return _resp(400, "invalid_json")

    auth = await _vendedor_autenticado(slug, ip, x_intake_secret)
    if isinstance(auth, JSONResponse):
        return auth
    vendedor, config = auth

    # Turnstile obligatorio y fallando cerrado: sin su secreto el alta pública no se ofrece.
    turnstile = config.lead_intake_turnstile.get_secret_value()
    if not turnstile:
        return _resp(503, "alta_apagada")
    token_turnstile = _texto(
        body.get("turnstile_token") or body.get("cf_turnstile_response"), _MAX_TURNSTILE
    )
    if not await _verify_turnstile(token_turnstile, turnstile, ip):
        return _resp(403, "turnstile_failed")

    if body.get("acepta_terminos") is not True:
        return _resp(422, "validation", campo="acepta_terminos")
    datos, invalido = _validar(body)
    if invalido:
        return _resp(422, "validation", campo=invalido)

    cap = await _capacidad(vendedor)
    if cap is None:
        return _resp(503, "alta_apagada")
    async with tenant_scope(vendedor):
        plan = await cap.plan_por_codigo(datos["plan_code"])
    if plan is None:
        return _resp(404, "plan_no_encontrado")

    documentos, version = await _documentos(vendedor)
    if version is not None and body.get("version_legal") != version:
        return _resp(409, "terminos_desactualizados", documentos=documentos, version_legal=version)

    huella_correo = antiabuso.huella_de_correo_normalizado(datos["email"])
    if huella_correo is None:
        return _resp(422, "validation", campo="email")
    # Tope diario del vendedor y cupo por correo: acotan los correos a terceros (ADR-0215 §Riesgos).
    # El del correo va primero: una solicitud que ese cupo rebota no gasta el cupo diario de los demás.
    if await _cupo(
        f"rl:alta_landing_mail:{vendedor}:{huella_correo}",
        ajustes.alta_landing_por_hora,
        _RATE_WINDOW_S,
        ip=ip,
        slug=slug,
    ):
        return _resp(429, "rate_limited")
    if await _cupo(
        f"rl:alta_landing_dia:{vendedor}", ajustes.alta_landing_por_dia, 86400, ip=ip, slug=slug
    ):
        return _resp(429, "rate_limited")

    token = secrets.token_urlsafe(32)
    solicitud = {
        "vendedor": str(vendedor),
        "datos": datos,
        "version_legal": version,
        "huella_correo": huella_correo,
        # Solo la FORMA del código; no se resuelve ni cuenta intentos hasta que el correo se verifique (HU-REF-18).
        "codigo_referido": atribucion.codigo_con_forma(body.get("codigo_referido")),
        "evidencia": {
            "aceptado_en": datetime.now(UTC).isoformat(),
            "ip": antiabuso.huella("ip", ip),
            "ua": hashlib.sha256(request.headers.get("user-agent", "").encode()).hexdigest()[:32],
        },
    }
    try:
        await get_redis().set(
            _clave_solicitud(vendedor, token),
            json.dumps(solicitud),
            ex=ajustes.alta_landing_token_ttl_s,
        )
    except RedisError:
        return _resp(503, "alta_apagada")

    url = f"{ajustes.landing_base_url.rstrip('/')}/comprar/confirmar#t={token}"
    asunto, cuerpo = _cuerpo_del_correo(url)
    try:
        enviado = await send_system_email(datos["email"], asunto, cuerpo, html_generico(asunto=asunto, cuerpo=cuerpo))
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        # Solo el tipo: el mensaje de `SMTPRecipientsRefused` trae la dirección (PII en logs).
        log.warning("alta_landing_correo_fallo", tenant_id=str(vendedor), error=type(exc).__name__)
        enviado = None
    if enviado is None:
        # Sin correo no hay verificación: no se deja una solicitud huérfana.
        try:
            await get_redis().delete(_clave_solicitud(vendedor, token))
        except RedisError:
            log.warning("alta_landing_solicitud_huerfana", tenant_id=str(vendedor))
        return _resp(503, "correo_no_disponible")
    return JSONResponse(
        {
            "ok": True,
            "estado": "pendiente_verificacion",
            "correo": _correo_enmascarado(datos["email"]),
        },
        status_code=202,
    )


# ----------------------------------------------------------------------------- POST /confirmar
async def _cliente_web(vendedor: uuid.UUID, datos: dict[str, str]) -> uuid.UUID:
    """Cliente web del vendedor por correo (la misma identidad del intake de leads). Las carreras las cubre el UNIQUE
    `(tenant_id, channel, external_id)`: se relee ante `IntegrityError`. Nunca se engancha por teléfono."""
    consulta = select(Customer).where(
        Customer.tenant_id == vendedor,
        Customer.channel == "web",
        func.lower(Customer.external_id) == datos["email"],
        Customer.deleted_at.is_(None),
    )
    async with tenant_scope(vendedor):
        for _ in range(2):
            try:
                async with get_session() as session:
                    cliente = (await session.execute(consulta)).scalar_one_or_none()
                    if cliente is None:
                        cliente = Customer(
                            tenant_id=vendedor,
                            channel="web",
                            external_id=datos["email"],
                            contact_phone=datos["telefono"],
                            name=datos["nombre"],
                        )
                        session.add(cliente)
                        await session.flush()
                    return cliente.id
            except IntegrityError:
                continue
    raise RuntimeError("no se pudo crear el cliente del alta")


async def _agente_de_cobro(vendedor: uuid.UUID) -> uuid.UUID | None:
    """El agente que atiende las inscripciones del vendedor (el único con Suscripciones instalada). El alta pública no
    tiene agente en foco y, sin él, el cargo se crea sin cuenta Wompi: el webhook de la cuenta del agente lo descarta
    (`wompi_webhook_cuenta_ajena`) y el pago aprobado nunca se aplica. Si hay cero o varios no se adivina: `None`."""
    try:
        async with tenant_scope(vendedor):
            agentes = await instalaciones_agente.agentes_con_pack(vendedor, "pack_subscriptions")
    except Exception:
        log.warning("alta_landing_sin_agente_de_cobro", tenant_id=str(vendedor), exc_info=True)
        return None
    if len(agentes) != 1:
        log.warning("alta_landing_agente_de_cobro_ambiguo", tenant_id=str(vendedor), candidatos=len(agentes))
        return None
    return agentes[0]


async def _registrar_referido(vendedor: uuid.UUID, customer_id: uuid.UUID, codigo: Any) -> str | None:
    """`registrado` si el código quedó atribuido, `no_aplicado` si venía uno y no se pudo, `None` si no venía.

    La respuesta es neutra a propósito (no distingue código inexistente de límite o programa apagado: no revela nada
    del referidor). El reintento con el mismo código (`ya_registrado`) cuenta como registrado.
    """
    if not isinstance(codigo, str) or not codigo:
        return None
    try:
        resultado = await atribucion.registrar_desde_alta(vendedor=vendedor, customer_id=customer_id, codigo=codigo)
    except Exception as exc:
        log.error("referral_alta_landing_fallo", tenant_id=str(vendedor), error=type(exc).__name__)
        return "no_aplicado"
    return "registrado" if resultado in (atribucion.REGISTRADO, atribucion.YA_REGISTRADO) else "no_aplicado"


async def _reponer(clave: str, crudo: str | bytes) -> None:
    """Devuelve la solicitud a Redis tras un fallo transitorio (NX: no pisa una reposición ni un token ya repuesto)."""
    try:
        await get_redis().set(clave, crudo, ex=3600, nx=True)
    except RedisError:
        log.warning("alta_landing_no_se_pudo_reponer")


_ERRORES_DE_INSCRIPCION: dict[str, tuple[int, str]] = {
    "terminos_pendientes": (409, "terminos_desactualizados"),
    "limite_de_altas": (429, "rate_limited"),
    "free_no_disponible": (409, "free_ya_usado"),
    "plan_no_encontrado": (404, "plan_no_encontrado"),
    "ya_tiene_suscripcion": (409, "ya_registrado"),
    "ya_tiene_este_plan": (409, "ya_registrado"),
    "faltan_datos": (422, "validation"),
    "dato_invalido": (422, "validation"),
}


@router.post("/{slug}/confirmar")
async def confirmar(
    slug: str, request: Request, x_intake_secret: str | None = Header(default=None)
) -> JSONResponse:
    ip = client_ip(request)
    if not _slug_valido(slug):
        return _resp(404, "tenant_unknown")
    if not await _redis_disponible():
        return _resp(503, "alta_apagada")
    if await _cupo(
        f"rl:alta_landing_conf:{slug}:{ip}", _CONFIRMAR_LIMITE, _RATE_WINDOW_S, ip=ip, slug=slug
    ):
        return _resp(429, "rate_limited")
    try:
        body = await request.json()
    except Exception:
        return _resp(400, "invalid_json")
    token = str((body or {}).get("token") or "") if isinstance(body, dict) else ""
    if not _TOKEN_RE.fullmatch(token):
        return _resp(410, "token_invalido")

    auth = await _vendedor_autenticado(slug, ip, x_intake_secret)
    if isinstance(auth, JSONResponse):
        return auth
    vendedor, _ = auth

    # Un solo uso: GETDEL. Un token de otro vendedor se consume pero no sirve aquí.
    clave = _clave_solicitud(vendedor, token)
    try:
        crudo = await get_redis().getdel(clave)
    except RedisError:
        return _resp(503, "alta_apagada")
    if not crudo:
        return _resp(410, "token_invalido")
    try:
        solicitud = json.loads(crudo)
    except ValueError:
        return _resp(410, "token_invalido")
    if solicitud.get("vendedor") != str(vendedor):
        return _resp(410, "token_invalido")

    documentos, version = await _documentos(vendedor)
    if version != solicitud.get("version_legal"):
        return _resp(409, "terminos_desactualizados", documentos=documentos, version_legal=version)

    cap = await _capacidad(vendedor)
    if cap is None:
        await _reponer(clave, crudo)
        return _resp(503, "alta_apagada")
    datos = solicitud["datos"]
    agente_de_cobro = await _agente_de_cobro(vendedor)
    referido: str | None = None
    try:
        customer_id = await _cliente_web(vendedor, datos)
        # Antes de inscribir: con un plan Free el alta puede completarse sin pausa y el referido nace en
        # `negocio_completado`, que lee la atribución vigente. Con su propio `try`: nunca frena la compra.
        referido = await _registrar_referido(vendedor, customer_id, solicitud.get("codigo_referido"))
        async with tenant_scope(vendedor):
            vista = await cap.inscribir(
                customer_id=customer_id,
                plan_code=datos["plan_code"],
                datos_alta={
                    k: datos[k] for k in ("nombre", "email", "telefono", "negocio", "vertical", "descripcion")
                },
                origen="landing",
                metodo_pago="pago_en_linea",
                terminos={
                    "acepta_terminos": True,
                    "canal": "web",
                    "clave_cupo": solicitud["huella_correo"],
                    "agente_id": str(agente_de_cobro) if agente_de_cobro else None,
                    "aceptacion_externa": {
                        **solicitud["evidencia"],
                        "version_legal": solicitud["version_legal"],
                        "huella_correo": solicitud["huella_correo"],
                        "confirmado_en": datetime.now(UTC).isoformat(),
                    },
                },
            )
    except SubscriptionError as exc:
        estado, error = _ERRORES_DE_INSCRIPCION.get(exc.code, (409, exc.code))
        log.info("alta_landing_rechazada", tenant_id=str(vendedor), code=exc.code)
        extra: dict[str, Any] = {}
        if error == "terminos_desactualizados":
            extra = {"documentos": documentos, "version_legal": version}
        if error == "free_ya_usado":
            extra = {"sugerir_plan_pago": True}
        # 429: transitorio. 422: lo arregla quien administra el negocio (p. ej. los campos que exige la inscripción) y el
        # enlace del correo sigue sirviendo después; quemarlo obligaba a repetir el formulario entero.
        if estado in (422, 429):
            await _reponer(clave, crudo)
        return _resp(estado, error, **extra)
    except Exception:
        # Un fallo inesperado no debe quemar el enlace del correo ni dejar un 500 sin forma.
        log.exception("alta_landing_error", tenant_id=str(vendedor))
        await _reponer(clave, crudo)
        return _resp(500, "error_interno")

    cargo = vista.get("cargo_inscripcion") or {}
    estado_sub = str(vista.get("estado") or "")
    pausado = await interruptor.pausado(vendedor)
    if estado_sub == "pendiente_pago":
        estado_alta = "pendiente_pago"
    elif pausado or version is None:
        estado_alta = "pendiente_revision"
    else:
        estado_alta = "trialing"
    salida: dict[str, Any] = {
        "ok": True,
        "estado": estado_alta,
        "numero_publico": vista.get("numero_publico"),
    }
    if cargo.get("link"):
        salida["link"] = cargo["link"]
    if referido is not None:
        salida["referido"] = referido
    log.info("alta_landing_confirmada", tenant_id=str(vendedor), estado=estado_alta)
    return JSONResponse(salida)
