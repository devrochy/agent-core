"""Chat web embebible: superficie pública (HU-CHAN-02).

`POST /api/v1/public/web-chat/{key}/messages` — un visitante envía un mensaje.
`GET  /api/v1/public/web-chat/{key}/messages?after=<iso|seq>` — el widget
recoge la respuesta del asistente por polling.
`POST /api/v1/public/web-chat/{key}/tap` — el visitante toca un botón interactivo
(plantilla con opciones, confirmación del motor o dato de un procedimiento); se
encola con `interactive_id` al mismo stream y el consumer lo atiende como en WhatsApp.
`POST /api/v1/public/web-chat/{key}/audio` — nota de voz del visitante (ADR-0234): el cuerpo es la
grabación; el id y el token de Turnstile van en encabezados.
`GET  /api/v1/public/web-chat/{key}/audio/{message_id}` — el audio de un mensaje de SU conversación.
`GET  /api/v1/public/web-chat/{key}/config` — config no sensible para el widget (incluye
`marca_propia`: con `true` el widget no muestra «SolversHub», HU-BILL-25).

Seguridad:
- La `key` es pública (va en el fragmento del widget) y resuelve el tenant.
- Solo se aceptan peticiones cuyo `Origin` esté en los dominios permitidos.
- Se exige un token de Turnstile si el tenant lo configuró.
- Rate limit por (widget, IP) y de keys inexistentes por IP, en Redis.
- El inbound se encola al MISMO stream que los demás canales: reutiliza el
  pipeline completo (kill-switch, cuotas, orquestador, guardrails).
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from redis.exceptions import RedisError
from sqlalchemy import or_, select, text

from core.db.models import Conversation, Customer, Message, utcnow
from core.db.session import get_session
from core.gateway import chat_web_audio
from core.gateway.pausa_automatica import motivo_pausa_automatica
from core.gateway.webhooks import INBOUND_STREAM
from core.kernel import superficie as superficie_del_kernel
from core.memory.working import get_redis
from core.security import rate_limit, turnstile
from core.security.login_lockout import client_ip
from core.shared import superficie
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope

log = get_logger(__name__)
router = APIRouter(prefix="/public/web-chat", tags=["public · web-chat"])

TURNSTILE_VERIFY_URL = turnstile.TURNSTILE_VERIFY_URL

# Rate limit en Redis (`core.security.rate_limit`), compartido entre instancias.
# Corre ANTES de tocar la base: resolver el tenant primero costaría una query
# por request aun con el cupo agotado. Dos cupos:
# - Por (widget, IP): la clave lleva la `key` pública del widget (1:1 con el
#   tenant) y no el `tenant_id`, que todavía no se conoce. Una IP no gasta el
#   cupo de otro tenant.
# - Keys inexistentes por IP: cada 404 suma un fallo; con el cupo lleno, esa IP
#   recibe 429 antes de resolver nada. Así una key al azar por request (que abre
#   un cupo nuevo cada vez) no llega sin freno a la base. Solo cuentan los
#   fallos, y no frenan a las keys que se sabe que existen (`_KNOWN_*`, se
#   anotan al resolver): visitantes de distintos tenants detrás de la misma IP
#   (CGNAT de los operadores móviles) no se cortan el chat entre sí, ni con
#   tráfico legítimo ni porque uno mande keys al azar.
_RATE_LIMIT = 30          # mensajes por (widget, IP) por ventana
_RATE_WINDOW_S = 60
_RATE_KEY_PREFIX = "rl:web_chat:messages"
_MISS_LIMIT = 20          # keys inexistentes por IP por ventana
_MISS_WINDOW_S = 60
_MISS_KEY_PREFIX = "rl:web_chat:misses"
_KNOWN_KEY_PREFIX = "rl:web_chat:known"
_KNOWN_TTL_S = 900
_WIDGET_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")  # `secrets.token_urlsafe`
# El `visitor_id` es la única identidad del visitante: quien lo conoce lee y escribe su conversación. Debe ser
# imposible de adivinar (el widget manda 32 hex de `crypto.randomUUID()`); un id corto como `juan` o `1` lo
# adivina cualquiera. 16 caracteres de un alfabeto seguro para URL y claves.
_VISITOR_ID_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")
_SUPERFICIE_RE = re.compile(r"([a-z]{2,20}):([a-z0-9-]{1,63})")  # ver `_pagina`

# Visitantes NUEVOS: cada `visitor_id` que el widget no había visto crea un cliente, y la cuota `clientes` del plan
# cuenta a todos (los de este canal también). Rotar ids llenaba la cuota y, con ella llena, el negocio dejaba de
# atender a los clientes nuevos de TODOS los canales. Dos cupos por hora: uno por (widget, IP), que frena a quien
# rota ids desde un lugar, y otro por widget, que acota el total aunque cambien las IPs. Un visitante que vuelve (o
# que recarga la página) no cuenta: lo marca `_VISITOR_SEEN_PREFIX`. Si Redis no responde, deja pasar (como los demás).
_NEW_VISITOR_IP_LIMIT = 10
_NEW_VISITOR_WIDGET_LIMIT = 120
_NEW_VISITOR_WINDOW_S = 3600
_NEW_VISITOR_IP_PREFIX = "rl:web_chat:new_ip"
_NEW_VISITOR_WIDGET_PREFIX = "rl:web_chat:new_widget"
_VISITOR_SEEN_PREFIX = "web_chat:visitor_seen"
_VISITOR_SEEN_TTL_S = 30 * 24 * 3600

# El widget muestra «escribiendo» mientras la última entrada del visitante no tiene respuesta. La ventana acota
# el globo cuando el turno se cae sin contestar (p. ej. escalado sin mensaje o pausa): nunca queda infinito.
_TYPING_WINDOW = timedelta(seconds=90)
_MAX_PAYLOAD = 256  # = `kernel/opciones/payload` y el `max_length` del playground
_MAX_TITULO_BOTON = 200  # solo para el texto visible de la burbuja del visitante
# El id de un botón puede ser el payload de una opción (`opt:`/`optc:`/`optn:`), el de una
# confirmación del motor (`confirmar:`) o el de un dato (`plan:premium`): todos son `algo:algo`
# sin espacios. La forma se valida aquí; quien decide si el toque se ejecuta es el consumer.
_PAYLOAD_BOTON = re.compile(r"^[^\s\x00-\x1f\x7f]{1,256}$")


def _rate_key(key: str, ip: str) -> str:
    # Una key que no puede ser de ningún widget no entra a la clave tal cual:
    # el path es input del visitante y no debe crear claves arbitrarias.
    # El marcador no cumple la regex: no comparte cupo con ninguna key real.
    key_part = key if _WIDGET_KEY_RE.fullmatch(key or "") else "!invalid"
    return f"{_RATE_KEY_PREFIX}:{key_part}:{ip}"


def _miss_bucket(ip: str) -> rate_limit.Bucket:
    return rate_limit.Bucket(f"{_MISS_KEY_PREFIX}:{ip}", _MISS_LIMIT, _MISS_WINDOW_S)


def _known_key(key: str) -> str | None:
    return f"{_KNOWN_KEY_PREFIX}:{key}" if _WIDGET_KEY_RE.fullmatch(key or "") else None


async def _visitantes_nuevos_excedidos(key: str, ip: str, visitor_id: str) -> bool:
    """True si este visitante es nuevo en el widget y `ip` o el widget superaron su cupo de visitantes nuevos por hora.

    El visitante se marca visto con `SET NX` (la clave lleva un hash del id, no el id); si se corta, la marca se retira
    para que el siguiente intento vuelva a contar como nuevo. Un visitante ya visto no gasta cupo."""
    visto = f"{_VISITOR_SEEN_PREFIX}:{key}:{hashlib.sha256(visitor_id.encode()).hexdigest()[:32]}"
    try:
        es_nuevo = bool(await get_redis().set(visto, "1", ex=_VISITOR_SEEN_TTL_S, nx=True))
    except RedisError:
        log.warning("web_chat_visitantes_nuevos_no_disponible")
        return False
    if not es_nuevo:
        return False
    # Primero la IP: si ya está cortada, no gasta el cupo del widget (una IP no puede agotarlo sola).
    excedido = await rate_limit.hit(
        rate_limit.Bucket(f"{_NEW_VISITOR_IP_PREFIX}:{key}:{ip}", _NEW_VISITOR_IP_LIMIT, _NEW_VISITOR_WINDOW_S),
        name="web_chat_new_ip",
    ) or await rate_limit.hit(
        rate_limit.Bucket(f"{_NEW_VISITOR_WIDGET_PREFIX}:{key}", _NEW_VISITOR_WIDGET_LIMIT, _NEW_VISITOR_WINDOW_S),
        name="web_chat_new_widget",
    )
    if excedido:
        try:
            await get_redis().delete(visto)
        except RedisError:
            log.warning("web_chat_visitantes_nuevos_no_disponible")
    return excedido


async def _rate_limited(key: str, ip: str) -> bool:
    """True si `ip` superó el cupo de este widget o, si no se sabe que la key
    existe, el de keys inexistentes.

    Si Redis no responde, deja pasar (fail-open): el `Origin` y Turnstile siguen
    siendo barreras, y el encolado del mensaje depende de Redis igual.
    """
    bucket = rate_limit.Bucket(_rate_key(key, ip), _RATE_LIMIT, _RATE_WINDOW_S)
    return await rate_limit.hit(
        bucket, guards=(_miss_bucket(ip),), known_key=_known_key(key), name="web_chat"
    )


def _norm(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def visitor_id_valido(visitor_id: str) -> bool:
    """True si el `visitor_id` tiene la forma y el largo de un id que nadie adivina (ver `_VISITOR_ID_RE`)."""
    return _VISITOR_ID_RE.fullmatch(visitor_id) is not None


def origin_allowed(origin: str, allowed: list[str]) -> bool:
    """True si `origin` está en la lista permitida. Comparación exacta de
    esquema+host (+puerto); se normaliza sin barra final."""
    if not origin:
        return False
    normalized = origin.rstrip("/").lower()
    return any(normalized == str(a).rstrip("/").lower() for a in allowed if a)


async def _verify_turnstile(token: str, secret: str, ip: str | None) -> bool:
    """Valida Turnstile (`siteverify`). Fail-closed. Ver `core.security.turnstile`."""
    return await turnstile.verificar(token, secret, ip)


async def _resolve_by_key(key: str) -> tuple[uuid.UUID, dict[str, Any]] | None:
    """Resuelve (tenant_id, config) por la clave pública del widget.

    `channel_connections` y `app_settings` tienen RLS forzada y la ruta pública no tiene tenant
    fijado: se resuelve con funciones `SECURITY DEFINER` que no permiten enumerar.

    1. La conexión `webchat` (ADR-0115 §4): `webchat_resolve(text)` (0086/0159) devuelve solo lo
       no secreto (negocio, conexión, habilitada, dominios, si hay secreto de Turnstile y su site
       key pública). `config` lleva `connection_id`, `turnstile` (bool) y `turnstile_site_key`; el
       secreto lo lee el POST con RLS (`_secreto_turnstile`).
    2. Si el negocio nunca tuvo una conexión `webchat` (antes del backfill), `web_chat_resolve`
       (0048) sobre `app_settings`, como antes; `config` trae ahí el secreto. Se retira en el
       *contract*.
    """
    if not key or len(key) > 128:
        return None
    async with get_session() as session:
        fila = (
            await session.execute(
                text(
                    "select tenant_id, connection_id, active, allowed_origins, has_secret, "
                    "turnstile_site_key from webchat_resolve(:k)"
                ),
                {"k": key},
            )
        ).first()
    if fila is not None:
        origenes = fila[3]
        return fila[0], {
            "enabled": bool(fila[2]),
            "allowed_origins": [str(o) for o in origenes if o] if isinstance(origenes, list) else [],
            "turnstile": bool(fila[4]),
            "turnstile_site_key": _norm(fila[5]),
            "connection_id": fila[1],
        }

    async with get_session() as session:
        row = (
            await session.execute(
                text("select tenant_id, config from web_chat_resolve(:k)"), {"k": key}
            )
        ).first()
    if row is None:
        return None
    tenant_id, config = row[0], dict(row[1] or {})
    from core.gateway import chat_web_conexion

    async with tenant_scope(tenant_id):
        async with get_session() as session:
            if await chat_web_conexion.tiene_alguna(session, tenant_id):
                # El negocio ya tiene (o tuvo) su conexión: la clave de `app_settings` que no está
                # en ella es vieja (o el widget se borró) y no revive.
                return None
    return tenant_id, config


async def _secreto_turnstile(tenant_id: uuid.UUID, config: dict[str, Any]) -> str:
    """El secreto de Turnstile: el de `app_settings` (camino anterior) o, si el widget es una
    conexión con secreto, el suyo, descifrado dentro del `tenant_scope` del negocio."""
    legacy = _norm(config.get("turnstile_secret"))
    connection_id = config.get("connection_id")
    if legacy or connection_id is None or not config.get("turnstile"):
        return legacy
    from core.gateway import chat_web_conexion

    try:
        async with tenant_scope(tenant_id):
            async with get_session() as session:
                return await chat_web_conexion.secreto_turnstile(session, tenant_id, connection_id)
    except Exception:  # p. ej. el secreto no se descifra (rotación de la clave maestra)
        # Sin detalle: el llamador responde 403 (falla cerrado).
        log.error("web_chat_secreto_ilegible", connection_id=str(connection_id))
        return ""


class _PaginaDesconocida(Exception):
    """`X-Chat-Superficie` no es una página de este negocio. No se atiende como el chat de siempre: ahí rigen otras reglas."""


async def _pagina(tenant_id: uuid.UUID, request: Request) -> tuple[str, str] | None:
    """(superficie, origen) de la página propia que contiene el chat, o `None` en el de siempre (ADR-0235, HU-TDA-12).

    La declara el navegador en `X-Chat-Superficie: <superficie>:<referencia>` y el servidor comprueba que sea de este
    negocio. Mentir solo lleva al otro chat, que también es público."""
    declarada = _norm(request.headers.get("x-chat-superficie"))
    if not declarada:
        return None
    partes = _SUPERFICIE_RE.fullmatch(declarada)
    if partes is None or not superficie_del_kernel.conocida(partes[1]):
        raise _PaginaDesconocida
    async with tenant_scope(tenant_id):
        origen = await superficie_del_kernel.origen(partes[1], partes[2])
    if origen is None:
        raise _PaginaDesconocida
    return partes[1], origen


async def _identidad(tenant_id: uuid.UUID, request: Request, visitor_id: str) -> str:
    """El identificador del visitante en la página desde la que escribe: en la tienda su charla es otra."""
    pagina = await _pagina(tenant_id, request)
    return superficie.identidad(pagina[0], visitor_id) if pagina is not None else visitor_id


def _pagina_desconocida() -> JSONResponse:
    return JSONResponse({"error": "unknown_page"}, status_code=422)


async def _conversacion_del_visitante(
    tenant_id: uuid.UUID, config: dict[str, Any], visitor_id: str
) -> Conversation | None:
    """La conversación viva del visitante en ESTE widget (o la de antes del backfill, sin conexión).

    El widget no tiene sesión: la identidad es el `visitor_id` aleatorio que guarda en el navegador.
    GET y el toque de un botón usan la misma búsqueda, así el payload de un visitante nunca cae en la
    conversación de otro (`resolver` lo vuelve a comprobar con `foreign_conversation`).
    """
    query = (
        select(Conversation)
        .join(Customer, Customer.id == Conversation.customer_id)
        .where(
            Conversation.tenant_id == tenant_id,
            Conversation.channel == "web",
            Conversation.deleted_at.is_(None),
            Customer.channel == "web",
            Customer.external_id == f"web:{visitor_id}",
            Customer.deleted_at.is_(None),
        )
    )
    connection_id = config.get("connection_id")
    if connection_id is not None:
        # Chat web como conexión (ADR-0115 §4): solo la conversación de ESTE widget. Con dos
        # widgets del negocio, un visitante no ve la del otro. Las de antes del backfill (sin
        # conexión) son del mismo visitante y negocio: se siguen viendo.
        query = query.where(
            or_(Conversation.connection_id == connection_id, Conversation.connection_id.is_(None))
        )
    async with get_session() as session:
        return (
            await session.execute(query.order_by(Conversation.started_at.desc()).limit(1))
        ).scalar_one_or_none()


async def _espera_a_una_persona(conversation: Conversation) -> bool:
    """True si el agente no va a contestar (pausa o conversación escalada): el globo sería falso (A-62).

    Solo el hecho: el motivo de la pausa es interno del negocio y no sale al visitante."""
    if conversation.bot_paused or conversation.status == "escalated":
        return True
    return await motivo_pausa_automatica(conversation) is not None


async def _esta_escribiendo(
    tenant_id: uuid.UUID, conversation_id: uuid.UUID
) -> bool:
    """True si la última entrada del visitante sigue sin respuesta (el turno está en curso).

    No hay websocket ni un contador fiable del orquestador: se deriva del propio historial. Un
    saliente (aunque esté `queued`) ya apaga el globo; la ventana de `_TYPING_WINDOW` evita que un
    turno caído lo deje encendido para siempre."""
    async with get_session() as session:
        fila = (
            await session.execute(
                select(Message.direction, Message.created_at)
                .where(
                    Message.tenant_id == tenant_id,
                    Message.conversation_id == conversation_id,
                    Message.deleted_at.is_(None),
                )
                .order_by(Message.created_at.desc())
                .limit(1)
            )
        ).first()
    if fila is None or fila[0] != "inbound":
        return False
    return utcnow() - fila[1] <= _TYPING_WINDOW


@router.get("/{key}/config")
async def web_chat_config(key: str, request: Request) -> JSONResponse:
    """Config no sensible para el widget. Nunca expone el secreto de Turnstile."""
    found = await _resolve_by_key(key)
    if found is None:
        return JSONResponse({"error": "unknown_key"}, status_code=404)
    tenant_id, config = found
    if not config.get("enabled"):
        return JSONResponse({"error": "disabled"}, status_code=403)
    try:
        pagina = await _pagina(tenant_id, request)
    except _PaginaDesconocida:
        return _pagina_desconocida()
    return JSONResponse(
        {
            "enabled": True,
            # A quién le habla el chat cuando vive en una página propia del negocio, como su tienda.
            "origen_pagina": pagina[1] if pagina is not None else None,
            "allowed_origins": list(config.get("allowed_origins", [])),
            "turnstile": bool(config.get("turnstile") or config.get("turnstile_secret")),
            # Pública: el widget la necesita para renderizar Turnstile. Vacía = el negocio no
            # tiene la protección configurada (o le falta la site key: el panel lo avisa).
            "turnstile_site_key": _norm(config.get("turnstile_site_key")),
            "marca_propia": await _marca_propia(tenant_id),
            # Notas de voz: el widget solo ofrece el micrófono si el negocio puede escucharlas.
            "audio": await _audio_disponible(tenant_id),
            "audio_max_segundos": chat_web_audio.MAX_SEGUNDOS,
        }
    )


async def _audio_disponible(tenant_id: uuid.UUID) -> bool:
    async with tenant_scope(tenant_id):
        return await chat_web_audio.disponible()


async def _marca_propia(tenant_id: uuid.UUID) -> bool:
    """¿El plan del negocio quita «SolversHub» del widget? (`features.marca_propia`, HU-BILL-25).

    Falla hacia mostrar la marca: el billing nunca tumba el widget."""
    from core.billing.features_del_plan import marca_propia_del_negocio

    try:
        return await marca_propia_del_negocio(tenant_id)
    except Exception as exc:  # ruta pública: sin traza en el log
        log.warning("web_chat_marca_propia_error", tenant_id=str(tenant_id), error=type(exc).__name__)
        return False


@router.post("/{key}/messages")
async def post_message(key: str, request: Request) -> JSONResponse:
    ip = client_ip(request)  # IP real detrás de proxies de confianza, no la del proxy
    if await _rate_limited(key, ip):
        return JSONResponse({"error": "rate_limited"}, status_code=429)

    found = await _resolve_by_key(key)
    if found is None:
        await rate_limit.record(_miss_bucket(ip), name="web_chat")
        return JSONResponse({"error": "unknown_key"}, status_code=404)
    if known := _known_key(key):
        await rate_limit.remember(known, _KNOWN_TTL_S, name="web_chat")
    tenant_id, config = found
    if not config.get("enabled"):
        return JSONResponse({"error": "disabled"}, status_code=403)

    # Dominio permitido: se valida el `Origin` contra la allowlist del tenant.
    origin = request.headers.get("origin") or ""
    allowed = list(config.get("allowed_origins", []))
    if not origin_allowed(origin, allowed):
        log.warning("web_chat_origin_rejected", key=key, origin=origin)
        return JSONResponse({"error": "origin_not_allowed"}, status_code=403)

    try:
        body: dict[str, Any] = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)

    content = _norm(body.get("content"))
    visitor_id = _norm(body.get("visitor_id"))
    turnstile_token = _norm(body.get("turnstile_token") or body.get("cf_turnstile_response"))
    if not content or len(content) > 2000 or not visitor_id_valido(visitor_id):
        return JSONResponse({"error": "validation"}, status_code=422)

    turnstile_secret = await _secreto_turnstile(tenant_id, config)
    if config.get("turnstile") and not turnstile_secret:
        # La conexión dice tener secreto pero no se pudo leer: falla cerrado.
        return JSONResponse({"error": "turnstile_failed"}, status_code=403)
    if turnstile_secret and not await _verify_turnstile(turnstile_token, turnstile_secret, ip):
        return JSONResponse({"error": "turnstile_failed"}, status_code=403)

    try:
        visitor_id = await _identidad(tenant_id, request, visitor_id)
    except _PaginaDesconocida:
        return _pagina_desconocida()
    # Después de Turnstile: un cliente que no pasó la protección no gasta el cupo de visitantes nuevos.
    if await _visitantes_nuevos_excedidos(key, ip, visitor_id):
        log.warning("web_chat_visitantes_nuevos_excedidos", key=key, tenant_id=str(tenant_id))
        return JSONResponse({"error": "rate_limited"}, status_code=429)

    # Id de mensaje propio (no lo da un proveedor externo): uuid por envío.
    external_message_id = f"web:{uuid.uuid4()}"

    fields = {
        "tenant_id": str(tenant_id),
        "provider": "web",
        "channel": "web",
        "external_message_id": external_message_id,
        "customer_external_id": f"web:{visitor_id}",
        "customer_name": "",
        "content": content,
        "connection_external_id": key,
        "media": json.dumps([]),
        "media_context": "",
    }
    await get_redis().xadd(INBOUND_STREAM, fields)
    return JSONResponse({"ok": True, "message_id": external_message_id})


@router.get("/{key}/messages")
async def get_messages(key: str, request: Request, after: str | None = None) -> JSONResponse:
    """Devuelve los mensajes de la conversación del visitante posteriores a
    `after` (ISO-8601 de `created_at` del último recibido). El widget hace
    polling con este cursor."""
    found = await _resolve_by_key(key)
    if found is None:
        return JSONResponse({"error": "unknown_key"}, status_code=404)
    tenant_id, config = found
    if not config.get("enabled"):
        return JSONResponse({"error": "disabled"}, status_code=403)

    origin = request.headers.get("origin") or ""
    if not origin_allowed(origin, list(config.get("allowed_origins", []))):
        return JSONResponse({"error": "origin_not_allowed"}, status_code=403)

    # El id viaja en el encabezado `X-Visitor-Id`: una URL queda en los logs de acceso del backend, del proxy y de
    # Cloudflare. El query `visitor_id` se acepta solo como respaldo mientras la landing se actualiza.
    visitor_id = _norm(request.headers.get("x-visitor-id") or request.query_params.get("visitor_id"))
    if not visitor_id_valido(visitor_id):
        return JSONResponse({"error": "validation"}, status_code=422)

    try:
        visitor_id = await _identidad(tenant_id, request, visitor_id)
    except _PaginaDesconocida:
        return _pagina_desconocida()

    since: datetime | None = None
    if after:
        try:
            since = datetime.fromisoformat(after)
        except ValueError:
            return JSONResponse({"error": "invalid_cursor"}, status_code=400)

    async with tenant_scope(tenant_id):
        conversation = await _conversacion_del_visitante(tenant_id, config, visitor_id)
        if conversation is None:
            return JSONResponse({"items": [], "typing": False, "waiting_for_person": False})
        async with get_session() as session:
            query = select(Message).where(
                Message.conversation_id == conversation.id,
                Message.tenant_id == tenant_id,
                Message.deleted_at.is_(None),
            )
            if since is not None:
                query = query.where(Message.created_at > since)
            rows = (
                await session.execute(query.order_by(Message.created_at).limit(50))
            ).scalars().all()
        espera_persona = await _espera_a_una_persona(conversation)
        escribiendo = not espera_persona and await _esta_escribiendo(tenant_id, conversation.id)

    items = [
        {
            "id": str(m.id),
            "direction": m.direction,
            "content": m.content,
            # Botones/listas de una plantilla con opciones (C3): el widget los pinta y el toque vuelve
            # por `POST /tap` con el `id` firmado. `None` en un mensaje de texto normal.
            "interactive": dict(m.interactive) if isinstance(m.interactive, dict) else None,
            # Nota de voz (ADR-0234): `listo` o `pendiente`; se pide a `GET /audio/{id}`. La transcripción es
            # el respaldo para el navegador que no reproduce el formato.
            "audio": chat_web_audio.estado(m),
            "transcripcion": m.media_transcription if chat_web_audio.estado(m) else None,
            "created_at": m.created_at.isoformat(),
        }
        for m in rows
    ]
    return JSONResponse({"items": items, "typing": escribiendo, "waiting_for_person": espera_persona})


@router.post("/{key}/tap")
async def tap_option(key: str, request: Request) -> JSONResponse:
    """Toque de un botón o fila en el chat web (ADR-0172, C3).

    Misma superficie que los mensajes: clave pública del widget, `Origin` permitido, rate limit y
    Turnstile si el negocio lo configuró. El `payload` lo firmó el servidor al enviar (opciones
    directas, confirmación del motor o un dato de la tarea). El toque se encola al MISMO stream que
    un mensaje del visitante con `interactive_id`, así el consumer aplica el mismo camino que en
    WhatsApp: el resolver de opciones (`opt:`/`optc:`/`optn:`), la confirmación firmada del motor
    (`confirmar:`) o el dato del procedimiento. Ni el `visitor_id` ni el payload permiten tocar otra
    conversación, y un payload manipulado se descarta sin ejecutar nada."""
    ip = client_ip(request)
    if await _rate_limited(key, ip):
        return JSONResponse({"error": "rate_limited"}, status_code=429)

    found = await _resolve_by_key(key)
    if found is None:
        await rate_limit.record(_miss_bucket(ip), name="web_chat")
        return JSONResponse({"error": "unknown_key"}, status_code=404)
    if known := _known_key(key):
        await rate_limit.remember(known, _KNOWN_TTL_S, name="web_chat")
    tenant_id, config = found
    if not config.get("enabled"):
        return JSONResponse({"error": "disabled"}, status_code=403)

    origin = request.headers.get("origin") or ""
    if not origin_allowed(origin, list(config.get("allowed_origins", []))):
        log.warning("web_chat_origin_rejected", key=key, origin=origin)
        return JSONResponse({"error": "origin_not_allowed"}, status_code=403)

    try:
        body: dict[str, Any] = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)

    payload_firmado = _norm(body.get("payload"))
    visitor_id = _norm(body.get("visitor_id"))
    # El título es solo el texto visible de la burbuja: una línea, sin controles ni saltos.
    titulo = re.sub(r"\s+", " ", _norm(body.get("titulo")))[:_MAX_TITULO_BOTON]
    turnstile_token = _norm(body.get("turnstile_token") or body.get("cf_turnstile_response"))
    if (
        not visitor_id_valido(visitor_id)
        or not payload_firmado
        or len(payload_firmado) > _MAX_PAYLOAD
        or not _PAYLOAD_BOTON.fullmatch(payload_firmado)
    ):
        return JSONResponse({"error": "invalid_payload"}, status_code=422)

    turnstile_secret = await _secreto_turnstile(tenant_id, config)
    if config.get("turnstile") and not turnstile_secret:
        return JSONResponse({"error": "turnstile_failed"}, status_code=403)
    if turnstile_secret and not await _verify_turnstile(turnstile_token, turnstile_secret, ip):
        return JSONResponse({"error": "turnstile_failed"}, status_code=403)

    try:
        visitor_id = await _identidad(tenant_id, request, visitor_id)
    except _PaginaDesconocida:
        return _pagina_desconocida()
    async with tenant_scope(tenant_id):
        if await _conversacion_del_visitante(tenant_id, config, visitor_id) is None:
            return JSONResponse({"error": "unknown_conversation"}, status_code=404)

    external_message_id = f"web:{uuid.uuid4()}"
    fields = {
        "tenant_id": str(tenant_id),
        "provider": "web",
        "channel": "web",
        "external_message_id": external_message_id,
        "customer_external_id": f"web:{visitor_id}",
        "customer_name": "",
        # Texto visible en la burbuja del visitante: el título del botón (el consumer no lo usa para
        # decidir el toque; manda `interactive_id`).
        "content": titulo or "Botón",
        "interactive_id": payload_firmado,
        "connection_external_id": key,
        "media": json.dumps([]),
        "media_context": "",
    }
    await get_redis().xadd(INBOUND_STREAM, fields)
    log.info("web_chat_tap", key=key, tenant_id=str(tenant_id), visitor_id_present=True)
    return JSONResponse({"ok": True, "message_id": external_message_id})


async def _leer_con_tope(request: Request, tope: int) -> bytes | None:
    """El cuerpo, o None si pasa de `tope`. Se corta al leer: `Content-Length` lo escribe el cliente."""
    declarado = request.headers.get("content-length") or ""
    if declarado.isdigit() and int(declarado) > tope:
        return None
    datos = bytearray()
    async for trozo in request.stream():
        datos.extend(trozo)
        if len(datos) > tope:
            return None
    return bytes(datos)


@router.post("/{key}/audio")
async def post_audio(key: str, request: Request) -> JSONResponse:
    """Nota de voz del visitante (ADR-0234). Mismas barreras que un mensaje, más un cupo propio.

    El cuerpo es la grabación (WebM, OGG o MP4); `X-Visitor-Id` y `X-Turnstile-Token` van en encabezados. Se
    convierte y se encola al MISMO stream: la transcripción, su costo y las respuestas fijas son las de siempre."""
    ip = client_ip(request)
    if await _rate_limited(key, ip):
        return JSONResponse({"error": "rate_limited"}, status_code=429)

    found = await _resolve_by_key(key)
    if found is None:
        await rate_limit.record(_miss_bucket(ip), name="web_chat")
        return JSONResponse({"error": "unknown_key"}, status_code=404)
    if known := _known_key(key):
        await rate_limit.remember(known, _KNOWN_TTL_S, name="web_chat")
    tenant_id, config = found
    if not config.get("enabled"):
        return JSONResponse({"error": "disabled"}, status_code=403)

    origin = request.headers.get("origin") or ""
    if not origin_allowed(origin, list(config.get("allowed_origins", []))):
        log.warning("web_chat_origin_rejected", key=key, origin=origin)
        return JSONResponse({"error": "origin_not_allowed"}, status_code=403)

    visitor_id = _norm(request.headers.get("x-visitor-id"))
    if not visitor_id_valido(visitor_id):
        return JSONResponse({"error": "validation"}, status_code=422)

    turnstile_secret = await _secreto_turnstile(tenant_id, config)
    if config.get("turnstile") and not turnstile_secret:
        return JSONResponse({"error": "turnstile_failed"}, status_code=403)
    if turnstile_secret and not await _verify_turnstile(
        _norm(request.headers.get("x-turnstile-token")), turnstile_secret, ip
    ):
        return JSONResponse({"error": "turnstile_failed"}, status_code=403)

    try:
        visitor_id = await _identidad(tenant_id, request, visitor_id)
    except _PaginaDesconocida:
        return _pagina_desconocida()
    if not await _audio_disponible(tenant_id):
        return JSONResponse({"error": "audio_unavailable"}, status_code=409)
    huella = hashlib.sha256(visitor_id.encode()).hexdigest()[:32]
    if await _visitantes_nuevos_excedidos(key, ip, visitor_id) or await chat_web_audio.excede_cupo(key, huella):
        log.warning("web_chat_audio_excedido", key=key, tenant_id=str(tenant_id))
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    async with tenant_scope(tenant_id):
        if not await chat_web_audio.con_saldo(tenant_id):
            # El texto sí entra: el turno decide qué contestar sin crédito.
            return JSONResponse({"error": "audio_unavailable"}, status_code=409)

    datos = await _leer_con_tope(request, chat_web_audio.MAX_BYTES)
    if datos is None:
        return JSONResponse({"error": "audio_too_large"}, status_code=413)
    try:
        ogg = await chat_web_audio.normalizar(datos)
    except chat_web_audio.AudioInvalido as exc:
        log.info("web_chat_audio_invalido", tenant_id=str(tenant_id), motivo=str(exc), bytes=len(datos))
        return JSONResponse({"error": "invalid_audio"}, status_code=422)
    except chat_web_audio.AudioOcupado:
        log.warning("web_chat_audio_ocupado", tenant_id=str(tenant_id))
        return JSONResponse({"error": "busy"}, status_code=503)

    external_message_id = f"web:{uuid.uuid4()}"
    descriptor = await chat_web_audio.dejar_en_redis(tenant_id, external_message_id, ogg)
    fields = {
        "tenant_id": str(tenant_id),
        "provider": "web",
        "channel": "web",
        "external_message_id": external_message_id,
        "customer_external_id": f"web:{visitor_id}",
        "customer_name": "",
        "content": "",
        "connection_external_id": key,
        "media": json.dumps([descriptor]),
        "media_context": "",
    }
    await get_redis().xadd(INBOUND_STREAM, fields)
    return JSONResponse({"ok": True, "message_id": external_message_id})


@router.get("/{key}/audio/{message_id}")
async def get_audio(key: str, message_id: uuid.UUID, request: Request) -> Response:
    """El audio de un mensaje de la conversación del visitante. 202 mientras la voz se crea; 404 si no hay, con el
    texto de respaldo cuando la nota no se pudo crear y nadie lo mandó escrito."""
    found = await _resolve_by_key(key)
    if found is None:
        return JSONResponse({"error": "unknown_key"}, status_code=404)
    tenant_id, config = found
    if not config.get("enabled"):
        return JSONResponse({"error": "disabled"}, status_code=403)
    if not origin_allowed(request.headers.get("origin") or "", list(config.get("allowed_origins", []))):
        return JSONResponse({"error": "origin_not_allowed"}, status_code=403)
    visitor_id = _norm(request.headers.get("x-visitor-id"))
    if not visitor_id_valido(visitor_id):
        return JSONResponse({"error": "validation"}, status_code=422)

    try:
        visitor_id = await _identidad(tenant_id, request, visitor_id)
    except _PaginaDesconocida:
        return _pagina_desconocida()
    async with tenant_scope(tenant_id):
        conversation = await _conversacion_del_visitante(tenant_id, config, visitor_id)
        if conversation is None:
            return JSONResponse({"error": "no_audio"}, status_code=404)
        async with get_session() as session:
            message = (
                await session.execute(
                    select(Message).where(
                        Message.id == message_id,
                        Message.tenant_id == tenant_id,
                        Message.conversation_id == conversation.id,
                        Message.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
        if message is None:
            return JSONResponse({"error": "no_audio"}, status_code=404)
        estado = chat_web_audio.estado(message)
        if estado == "pendiente":
            return JSONResponse({"estado": "pendiente"}, status_code=202)
        ruta = await chat_web_audio.archivo(message) if estado == "listo" else None
        if ruta is None:
            respaldo = await chat_web_audio.texto_de_respaldo(message)
            return JSONResponse({"error": "no_audio", "texto": respaldo}, status_code=404)
    return FileResponse(
        ruta,
        media_type=chat_web_audio.MIME_SALIDA if ruta.suffix == ".ogg" else None,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )
