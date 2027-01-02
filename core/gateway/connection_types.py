"""Catálogo de tipos de conexión (ADR-0069).

La fuente de verdad de los tipos de conexión es este módulo (tipado, versionado en
git). `sync_connection_types()` lo espeja a la tabla de sistema `connection_types`
(sin RLS, excepción deliberada con el mismo criterio que `plans`/ADR-0045) para que
el panel y las FKs lo consulten. Mismo patrón que `core/billing/plans.py`.

`credentials_schema` es un JSON Schema: lo renderiza el FormEngine del panel
(`core/admin/form_generator.py`) y lo usa `save_connection` para validar/normalizar.

Este catálogo describe **presentación, credenciales y capacidades de envío** (`CAPACIDADES_POR_TIPO`) de cada
tipo. Los adaptadores de canal siguen viviendo en `agent_core.channels` (ADR-0052); acá no hay routing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from core.shared.logger import get_logger

log = get_logger(__name__)

# Categorías (agrupan el selector del panel y acotan la primacía de mensajería).
CATEGORY_COMMUNICATION = "comunicacion"
CATEGORY_EMAIL = "correo"
CATEGORY_CALENDAR = "calendario"
CATEGORY_PAYMENTS = "pagos"

CATEGORY_ORDER: tuple[str, ...] = (
    CATEGORY_COMMUNICATION,
    CATEGORY_EMAIL,
    CATEGORY_CALENDAR,
    CATEGORY_PAYMENTS,
)

CATEGORY_LABELS: dict[str, str] = {
    CATEGORY_COMMUNICATION: "Comunicación",
    CATEGORY_EMAIL: "Correo",
    CATEGORY_CALENDAR: "Calendario",
    CATEGORY_PAYMENTS: "Pagos",
}

# Forma en que el panel configura el tipo.
SETUP_MANUAL = "manual"  # formulario de credenciales generado del schema
SETUP_WIZARD = "wizard"  # flujo propio (p. ej. wizard OAuth/Embedded Signup)


@dataclass(frozen=True)
class ConnectionType:
    id: str
    category: str
    label: str
    provider: str
    channel: str = ""
    icon: str = ""
    description: str = ""
    credentials_schema: dict[str, Any] = field(default_factory=dict)
    # Clave de credencial que se usa como `external_id` de la conexión.
    external_id_key: str = ""
    # URL del flujo de alta para `setup_kind=wizard` (los `manual` van al form).
    setup_path: str = ""
    produces_conversations: bool = False
    available: bool = True
    setup_kind: str = SETUP_MANUAL
    sort_order: int = 0
    # Aparece en el selector de alta del panel. `webchat` no (ADR-0115, adenda de la segunda
    # parte de HU-AOS-11): el widget se configura en Configuración → Chat web, que crea su
    # conexión; la consola de conexiones es HU-AOS-23.
    en_selector: bool = True
    # Canal que se abre por negocio (`core.gateway.twilio.bandera`, ADR-0186 §12): con `available=False`, el
    # tipo solo está disponible en el catálogo de los negocios que tienen la bandera encendida.
    bandera_negocio: str = ""


_META_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "phone_number_id": {"type": "string", "title": "Phone Number ID"},
        "app_secret": {
            "type": "string",
            "title": "App Secret",
            "format": "password",
            "writeOnly": True,
        },
        "access_token": {
            "type": "string",
            "title": "Access Token",
            "format": "password",
            "writeOnly": True,
        },
        "verify_token": {
            "type": "string",
            "title": "Verify Token",
            "format": "password",
            "writeOnly": True,
        },
    },
    # HU-ARCH-05: sin `app_secret` el webhook no puede verificar la firma y el
    # alta se rechaza (fail-closed). Vienen del wizard de Embedded Signup.
    "required": ["phone_number_id", "app_secret"],
}

_EMAIL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "host": {"type": "string", "title": "Servidor SMTP", "description": "ej. smtp.gmail.com"},
        "port": {
            "type": "integer",
            "title": "Puerto",
            "default": 587,
            "minimum": 1,
            "maximum": 65535,
        },
        "username": {"type": "string", "title": "Usuario SMTP"},
        "password": {
            "type": "string",
            "title": "Contraseña SMTP",
            "format": "password",
            "writeOnly": True,
        },
        "from_address": {"type": "string", "title": "Remitente (email)"},
        # HU-CONN-29: cifrado explícito. `use_tls` solo se lee en conexiones viejas (sin `security`).
        "security": {
            "type": "string",
            "title": "Seguridad",
            "enum": ["ssl", "starttls"],
            "x-enumLabels": ["SSL (puerto 465)", "STARTTLS (puerto 587)"],
            "description": "SSL (puerto 465) o STARTTLS (puerto 587)",
        },
        "use_tls": {"type": "boolean", "title": "Usar TLS", "default": True, "oculto": True},
    },
    "required": ["host", "port", "username", "password", "from_address", "security"],
}

_CALENDAR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "access_token": {"type": "string", "format": "password", "writeOnly": True},
        "refresh_token": {"type": "string", "format": "password", "writeOnly": True},
        "expires_at": {"type": "integer", "title": "Expiración (epoch)"},
        "account_email": {"type": "string", "title": "Cuenta de Google"},
    },
}

# Debe coincidir con el seed de la migración `0038`.
_TWILIO_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "account_sid": {"type": "string", "title": "Account SID", "pattern": "^AC[0-9a-f]{32}$"},
        "auth_token": {
            "type": "string",
            "title": "Auth Token",
            "format": "password",
            "writeOnly": True,
        },
        "sender_e164": {
            "type": "string",
            "title": "Número de WhatsApp",
            "pattern": "^\\+[1-9]\\d{6,14}$",
        },
    },
    "required": ["account_sid", "auth_token", "sender_e164"],
}

# El alta (`core.gateway.telegram`) arma las claves: el token que pega el negocio, el `bot_id` que devuelve `getMe` (no
# es secreto; es la clave de ruteo y de «un bot, un negocio») y el secreto aleatorio del webhook.
_TELEGRAM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "bot_id": {"type": "string", "title": "ID del bot", "pattern": "^[1-9][0-9]{0,19}$"},
        "bot_token": {
            "type": "string",
            "title": "Token del bot",
            "format": "password",
            "writeOnly": True,
        },
        "webhook_secret": {"type": "string", "format": "password", "writeOnly": True},
    },
    "required": ["bot_token", "bot_id"],
}


CONNECTION_TYPES: tuple[ConnectionType, ...] = (
    ConnectionType(
        id="whatsapp_meta",
        category=CATEGORY_COMMUNICATION,
        channel="whatsapp",
        label="WhatsApp",
        provider="meta",
        icon="bi-whatsapp",
        description="Meta Cloud API",
        credentials_schema=_META_SCHEMA,
        external_id_key="phone_number_id",
        setup_path="/admin/conexiones/wizard/whatsapp/elegir-entorno",
        produces_conversations=True,
        available=True,
        setup_kind=SETUP_WIZARD,
        sort_order=10,
    ),
    ConnectionType(
        id="whatsapp_waweb",
        category=CATEGORY_COMMUNICATION,
        channel="whatsapp",
        label="WhatsApp (vincular por QR)",
        provider="waweb",
        icon="bi-phone",
        description="Número propio por QR — canal no oficial, con riesgo de suspensión",
        produces_conversations=True,
        available=True,
        setup_kind=SETUP_WIZARD,
        setup_path="/admin/conexiones/waweb",
        sort_order=15,
    ),
    ConnectionType(
        id="instagram_meta",
        category=CATEGORY_COMMUNICATION,
        channel="instagram",
        label="Instagram",
        provider="meta",
        icon="bi-instagram",
        description="Mensajes directos vía Meta",
        external_id_key="account_id",
        produces_conversations=True,
        available=True,
        setup_kind=SETUP_WIZARD,
        sort_order=20,
    ),
    ConnectionType(
        id="messenger_meta",
        category=CATEGORY_COMMUNICATION,
        channel="messenger",
        label="Messenger",
        provider="meta",
        icon="bi-messenger",
        description="Página de Facebook vía Meta",
        external_id_key="page_id",
        produces_conversations=True,
        available=True,
        setup_kind=SETUP_WIZARD,
        sort_order=30,
    ),
    ConnectionType(
        id="whatsapp_twilio",
        category=CATEGORY_COMMUNICATION,
        channel="whatsapp",
        label="WhatsApp",
        provider="twilio",
        icon="bi-whatsapp",
        description="vía Twilio",
        # Lo arma el alta guiada (`core.gateway.twilio.alta`, ADR-0186 §3), no el formulario manual: el negocio
        # pega el Account SID y el Auth Token y elige el número de la lista que trae Twilio. El esquema existe
        # para que `normalize_credentials` conserve estas claves; `sender_e164` es la clave de ruteo.
        credentials_schema=_TWILIO_SCHEMA,
        external_id_key="sender_e164",
        produces_conversations=True,
        available=False,
        bandera_negocio="whatsapp_twilio",
        setup_kind=SETUP_WIZARD,
        sort_order=31,
    ),
    ConnectionType(
        # Telegram con bot propio por negocio (ADR-0199, D-74). Lo arma el alta guiada (`core.gateway.telegram`): el
        # negocio pega el token de @BotFather y `external_id` es el `bot_id` que devuelve `getMe` (no sale del token).
        # Para todos los negocios, sin `bandera_negocio`; solo lo cierra su kill-switch de entorno (`core.gateway.telegram.habilitado`).
        id="telegram",
        category=CATEGORY_COMMUNICATION,
        channel="telegram",
        label="Telegram",
        provider="telegram",
        icon="bi-telegram",
        description="Bot propio de Telegram",
        credentials_schema=_TELEGRAM_SCHEMA,
        external_id_key="bot_id",
        produces_conversations=True,
        available=True,
        setup_kind=SETUP_WIZARD,
        sort_order=33,
    ),
    ConnectionType(
        id="whatsapp_plivo",
        category=CATEGORY_COMMUNICATION,
        channel="whatsapp",
        label="WhatsApp",
        provider="plivo",
        icon="bi-whatsapp",
        description="vía Plivo",
        produces_conversations=True,
        available=False,
        setup_kind=SETUP_MANUAL,
        sort_order=32,
    ),
    ConnectionType(
        # Chat web embebible como conexión (ADR-0115 §4). `external_id` es la clave pública del
        # widget, aleatoria y generada por el servidor (`chat_web_conexion.nueva_clave`): no la
        # da el negocio, por eso no hay `external_id_key` ni credenciales en el formulario. El
        # secreto de Turnstile va en `credentials_encrypted` y los dominios en `settings`.
        id="webchat",
        category=CATEGORY_COMMUNICATION,
        channel="web",
        label="Chat web",
        provider="web",
        icon="bi-chat-dots",
        description="Widget de chat para tu sitio web",
        produces_conversations=True,
        available=True,
        setup_kind=SETUP_WIZARD,
        setup_path="/admin/configuracion",
        sort_order=35,
        en_selector=False,
    ),
    ConnectionType(
        # Conexión interna del Centro de pruebas (ADR-0115, adenda 2026-10-24): cada negocio tiene
        # una, creada al primer uso, para que la conversación de prueba también tenga
        # `connection_id` (el contract lo vuelve obligatorio). No es un canal: no produce
        # conversaciones de clientes (no entra en backfills, releases ni migración a v3), no tiene
        # credenciales ni se ve en el panel de conexiones.
        id="playground",
        category=CATEGORY_COMMUNICATION,
        channel="test",
        label="Centro de pruebas",
        provider="internal",
        icon="bi-bug",
        description="Conexión interna del Centro de pruebas",
        produces_conversations=False,
        available=True,
        setup_kind=SETUP_WIZARD,
        sort_order=36,
        en_selector=False,
    ),
    ConnectionType(
        id="email_smtp",
        category=CATEGORY_EMAIL,
        channel="email",
        label="Correo (SMTP)",
        provider="smtp",
        icon="bi-envelope",
        description="Envío de correos desde tu propio servidor SMTP",
        credentials_schema=_EMAIL_SCHEMA,
        external_id_key="from_address",
        produces_conversations=True,
        available=True,
        setup_kind=SETUP_MANUAL,
        sort_order=40,
    ),
    ConnectionType(
        id="google_calendar",
        category=CATEGORY_CALENDAR,
        channel="",
        label="Google Calendar",
        provider="google",
        icon="bi-calendar-check",
        description="Agendamiento de citas con OAuth2 de Google",
        credentials_schema=_CALENDAR_SCHEMA,
        external_id_key="account_email",
        setup_path="/admin/plugins/pack_calendar/oauth",
        produces_conversations=False,
        available=True,
        setup_kind=SETUP_WIZARD,
        sort_order=50,
    ),
    ConnectionType(
        # Cuentas Wompi del negocio (ADR-0190, HU-AOS-66). No es un canal ni crea filas en `connections`: el alta
        # lleva a la pantalla de cuentas del panel (Conexiones › Pagos), donde se guardan las llaves.
        id="wompi_payments",
        category=CATEGORY_PAYMENTS,
        channel="",
        label="Wompi",
        provider="wompi",
        icon="bi-credit-card",
        description="Cobros en línea: registra tus llaves de Wompi",
        setup_path="/connections/payments",
        produces_conversations=False,
        available=True,
        setup_kind=SETUP_WIZARD,
        sort_order=60,
    ),
)

BY_ID: dict[str, ConnectionType] = {t.id: t for t in CONNECTION_TYPES}

WHATSAPP_META = "whatsapp_meta"
MESSENGER_META = "messenger_meta"
INSTAGRAM_META = "instagram_meta"
WHATSAPP_TWILIO = "whatsapp_twilio"
TELEGRAM = "telegram"
WEBCHAT = "webchat"
PLAYGROUND = "playground"


# --------------------------------------------------------------------------- capacidades por canal
# SPEC-40 / pista C1: UNA tabla de lo que cada tipo de conexión admite al enviar un mensaje con opciones. Antes las
# reglas vivían en tres `if channel == ...` (`kernel/opciones/envio.py`, `gateway/sender.py`,
# `orchestrator/opciones_toque.py`); ahora esos sitios (y el catálogo de mensajes) preguntan aquí. C1 NO cambia
# comportamiento: la tabla reproduce lo que esos `if` ya hacían.
@dataclass(frozen=True)
class CapacidadesCanal:
    """Qué admite un canal/proveedor. Todo en False = solo texto."""

    # Botones de respuesta rápida (`interactive.type == "button"`).
    botones: bool = False
    # Lista de opciones (`interactive.type == "list"`).
    lista: bool = False
    # Plantilla aprobada por el proveedor: sirve para escribir fuera de la ventana de atención.
    plantilla_aprobada: bool = False
    # El canal tiene ventana de 24 h para texto libre/interactivos Y plantilla para salir de ella (WhatsApp Meta).
    # Messenger e Instagram tienen su ventana de 24 h SIN plantillas y aquí figuran en False: la regla vigente para
    # ellos es `sender.validate_service_window` (y `avisos_canal.CON_VENTANA` en los avisos por evento).
    ventana_24h: bool = False
    # El canal interpreta la respuesta «1» / el título de una opción como un toque (menú numerado, pista C2):
    # el consumer la resuelve ANTES del LLM (`kernel/opciones/respuesta_texto.py`, ADR-0172 adenda C2). Solo los
    # canales de texto donde el cliente contesta con un mensaje corto; el correo no (el cuerpo trae citado y firma).
    respuesta_numerica: bool = False
    # El adaptador de salida sabe mandar una nota de voz (`send_audio`, ADR-0197). La política de voz de `pack-voice`
    # elige voz en cualquier conexión con esta capacidad, sin atarse a un proveedor.
    voz: bool = False
    # La nota de voz solo contesta a un audio del cliente, aunque el agente esté en «siempre» (chat web, ADR-0234: el
    # visitante es anónimo y cada nota cuesta).
    voz_solo_a_audio: bool = False
    # Botón que le pide al cliente compartir su teléfono (`interactive.type == "contacto"`, ADR-0199 §10). Lo usa la
    # tool del core `pedir_telefono`; solo Telegram lo tiene (`request_contact` del teclado de respuesta).
    pedir_contacto: bool = False
    # Botón que hace algo en la página donde está el chat (`interactive.type == "accion_de_pagina"`, ADR-0235): no vuelve
    # al agente. Solo el chat web.
    accion_de_pagina: bool = False

    def admite(self, tipo_interactivo: object) -> bool:
        """¿Admite este `interactive.type` (`button` | `list` | `contacto` | `accion_de_pagina`)?"""
        if tipo_interactivo == "button":
            return self.botones
        if tipo_interactivo == "list":
            return self.lista
        if tipo_interactivo == "contacto":
            return self.pedir_contacto
        if tipo_interactivo == "accion_de_pagina":
            return self.accion_de_pagina
        return False


SOLO_TEXTO = CapacidadesCanal()
# Solo texto, pero el menú numerado se contesta con «1» o con el título (pista C2).
TEXTO_CON_MENU = CapacidadesCanal(respuesta_numerica=True)

# Por `ConnectionType.id`. Un tipo de conexión con canal que falte aquí hace fallar
# `tests/test_capacidades_canal.py`: un canal nuevo declara sus capacidades a propósito, no por omisión.
CAPACIDADES_POR_TIPO: dict[str, CapacidadesCanal] = {
    # WhatsApp Cloud: botones y lista dentro de la ventana de 24 h; fuera, plantilla aprobada (QUICK_REPLY).
    "whatsapp_meta": CapacidadesCanal(
        botones=True, lista=True, plantilla_aprobada=True, ventana_24h=True
    ),
    # Por QR (neonize): solo texto entrante y saliente, sin plantillas ni ventana (ADR-0103).
    "whatsapp_waweb": CapacidadesCanal(respuesta_numerica=True, voz=True),
    # WhatsApp vía Twilio (ADR-0186): botones y lista dentro de la ventana de 24 h como Content `twilio/quick-reply` y
    # `twilio/list-picker` (PR-7i); fuera, plantilla aprobada de la Content API (PR-7a). Las opciones directas fuera de
    # la ventana buscan la contraparte de Meta, que una conversación de Twilio no tiene: no sale nada (`sin_plantilla`).
    "whatsapp_twilio": CapacidadesCanal(
        botones=True, lista=True, plantilla_aprobada=True, ventana_24h=True
    ),
    # Telegram (ADR-0199): botones y lista como teclado inline (una fila por opción; la lista no se degrada en el
    # adaptador, adenda §9 del ADR-0186). Sin ventana ni plantillas: Telegram no las tiene. Es el único que pide el
    # teléfono con un botón (`request_contact`, ADR-0199 §10).
    "telegram": CapacidadesCanal(botones=True, lista=True, voz=True, pedir_contacto=True),
    "whatsapp_plivo": SOLO_TEXTO,
    "instagram_meta": TEXTO_CON_MENU,
    "messenger_meta": TEXTO_CON_MENU,
    # Chat web (ADR-0172, C3): el widget pinta botones y listas igual que el playground, dentro de los topes de
    # Meta. No tiene ventana ni plantilla: `send_interactive_to_conversation` guarda el interactivo y el visitante
    # lo toca en el navegador; el toque entra por `POST /api/v1/public/web-chat/{key}/tap` con el payload firmado.
    # La nota de voz se queda guardada y el widget la pide por `GET /audio/{id}` (ADR-0234).
    "webchat": CapacidadesCanal(
        botones=True, lista=True, voz=True, voz_solo_a_audio=True, accion_de_pagina=True
    ),
    "email_smtp": SOLO_TEXTO,
    # Playground (canal `test`, SPEC-40 B1): el navegador pinta los botones; sin proveedor, ventana ni plantilla.
    # `lista=True` porque hoy acepta lo mismo que Meta (`interactivo_valido`); el panel (B2) decide cómo lo pinta.
    "playground": CapacidadesCanal(botones=True, lista=True),
}


def _tipos_del_canal(channel: str) -> list[ConnectionType]:
    return [t for t in CONNECTION_TYPES if channel and t.channel == channel]


def capacidades_de(channel: str, provider: str | None = "") -> CapacidadesCanal:
    """Capacidades de un `(canal, proveedor)`: el tipo de conexión que los declara, o, si el proveedor no se
    conoce o no está en el catálogo, las que comparten TODOS los tipos del canal (p. ej. `instagram` sin
    proveedor, `test`). Si el canal tiene proveedores con capacidades distintas (`whatsapp`) y el proveedor no
    es uno conocido, o el canal no existe, solo texto: lo seguro es no ofrecer lo que no se sabe que existe."""
    tipos = _tipos_del_canal(channel)
    for t in tipos:
        if provider and t.provider == provider:
            return CAPACIDADES_POR_TIPO[t.id]
    distintas = {CAPACIDADES_POR_TIPO[t.id] for t in tipos}
    return next(iter(distintas)) if len(distintas) == 1 else SOLO_TEXTO


def tipo_de_conexion(channel: str, provider: str | None = "") -> str | None:
    """`ConnectionType.id` de un `(canal, proveedor)`, o None si no se puede saber: el proveedor coincide con el de
    un tipo del canal, o el canal tiene un solo tipo (`web`, `messenger`, `instagram`). WhatsApp sin un proveedor
    conocido es None (hay varios tipos). Es la clave de los textos por canal de los avisos (ADR-0178 D2)."""
    tipos = _tipos_del_canal(channel)
    for t in tipos:
        if provider and t.provider == provider:
            return t.id
    return tipos[0].id if len(tipos) == 1 else None


def capacidades_del_canal(channel: str) -> CapacidadesCanal:
    """Lo MÁXIMO que admite el canal con cualquiera de sus proveedores (O lógico). Es el filtro previo a conocer
    el proveedor (resolverlo cuesta una consulta); la decisión final es `capacidades_de(canal, proveedor)`. Un
    canal desconocido es solo texto."""
    tipos = _tipos_del_canal(channel)
    return CapacidadesCanal(
        **{
            campo: any(getattr(CAPACIDADES_POR_TIPO[t.id], campo) for t in tipos)
            for campo in CapacidadesCanal.__dataclass_fields__
        }
    )


def canales_con(capacidad: str) -> list[str]:
    """Canales de CLIENTES (conversaciones reales, no el playground) que tienen esta capacidad en algún
    proveedor, en el orden del catálogo. Lo usa el catálogo de mensajes para `canales_soportados`."""
    if capacidad not in CapacidadesCanal.__dataclass_fields__:
        raise ValueError(f"capacidad desconocida: {capacidad}")
    canales: list[str] = []
    for t in connection_types():
        if (
            t.channel
            and t.produces_conversations
            # Un tipo oculto para todos (sin bandera por negocio, como Telegram hasta el PR core 4, ADR-0199) todavía
            # no recibe conversaciones: el catálogo de mensajes no lo ofrece.
            and (t.available or t.bandera_negocio)
            and getattr(CAPACIDADES_POR_TIPO[t.id], capacidad)
        ):
            if t.channel not in canales:
                canales.append(t.channel)
    return canales


def get_connection_type(type_id: str) -> ConnectionType | None:
    return BY_ID.get(type_id)


def connection_types() -> list[ConnectionType]:
    """Tipos ordenados para el panel (incluye no disponibles)."""
    return sorted(CONNECTION_TYPES, key=lambda t: t.sort_order)


def available_types() -> list[ConnectionType]:
    return [t for t in connection_types() if t.available]


def available_types_by_category() -> dict[str, list[ConnectionType]]:
    """Tipos disponibles agrupados por categoría, preservando el orden declarado."""
    grouped: dict[str, list[ConnectionType]] = {c: [] for c in CATEGORY_ORDER}
    for t in available_types():
        grouped.setdefault(t.category, []).append(t)
    return grouped


def types_by_category(include_unavailable: bool = True) -> list[dict[str, Any]]:
    """Tipos agrupados por categoría para el selector del panel.

    Devuelve `[{category, label, items: [ConnectionType, ...]}]`, omitiendo
    categorías vacías y preservando el orden declarado.
    """
    groups: list[dict[str, Any]] = []
    for cat in CATEGORY_ORDER:
        items = [
            t
            for t in connection_types()
            if t.category == cat and t.en_selector and (include_unavailable or t.available)
        ]
        if items:
            groups.append({"category": cat, "label": CATEGORY_LABELS[cat], "items": items})
    return groups


def disponible_para(ctype: ConnectionType, tenant_settings: object) -> bool:
    """¿El tipo está disponible para este negocio? Los tipos con `bandera_negocio` lo están solo con su bandera
    encendida en `tenants.settings` (ADR-0186 §12); los demás, según `available`. Telegram, además, solo con su
    kill-switch encendido (ADR-0199): se mira ANTES de `available` para que encender el tipo no lo salte."""
    if ctype.id == TELEGRAM:
        from core.gateway.telegram.habilitado import habilitado

        if not habilitado():
            return False
    if ctype.available:
        return True
    if not ctype.bandera_negocio:
        return False
    from core.gateway.twilio.bandera import habilitado_desde

    return habilitado_desde(tenant_settings, ctype.bandera_negocio)


def setup_url(ctype: ConnectionType) -> str:
    """URL del flujo de alta del tipo (vacío si el tipo no está disponible)."""
    if not ctype.available:
        return ""
    if ctype.setup_kind == SETUP_WIZARD:
        return ctype.setup_path
    return f"/admin/conexiones/nuevo?type={ctype.id}"


def messaging_type_ids() -> set[str]:
    """Tipos de la categoría de mensajería: solo ellos pueden ser "primarios"."""
    return {t.id for t in CONNECTION_TYPES if t.category == CATEGORY_COMMUNICATION}


def normalize_credentials(
    ctype: ConnectionType,
    values: dict[str, Any],
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Filtra y tipa las credenciales según el `credentials_schema` del tipo.

    - Descarta claves que no declara el schema (nada de "guardar cualquier cosa").
    - Coacciona integer/boolean/string.
    - Un campo secreto o vacío conserva el valor previo (editar sin pisar el secreto).
    """
    previous = previous or {}
    props: dict[str, Any] = ctype.credentials_schema.get("properties", {}) or {}
    out: dict[str, Any] = {}
    for key, prop in props.items():
        if not isinstance(prop, dict):
            continue
        ptype = prop.get("type")
        val = values.get(key, None)
        if val is None or val == "":
            if key in previous and previous[key] not in (None, ""):
                out[key] = previous[key]
                continue
            if val is None and "default" in prop:
                out[key] = prop["default"]
            continue
        if ptype == "integer":
            try:
                out[key] = int(val)
            except (TypeError, ValueError):
                out[key] = prop.get("default")
        elif ptype == "boolean":
            out[key] = val in (True, "true", "on", "1", 1)
        else:
            out[key] = str(val)
    return out


def external_id_for(ctype: ConnectionType, credentials: dict[str, Any]) -> str:
    """Valor de `external_id` de la conexión según el tipo (vacío si no aplica)."""
    if not ctype.external_id_key:
        return ""
    return str(credentials.get(ctype.external_id_key, "") or "")


async def sync_connection_types() -> int:
    """Espeja el catálogo de código a la tabla `connection_types` (upsert idempotente).

    Escribe vía `upsert_connection_type()` SECURITY DEFINER: `app_runtime` solo
    tiene SELECT sobre el catálogo, que es global y no debe ser alterable desde
    una sesión de tenant. Mismo patrón que `sync_plans()` (ADR-0045).

    No borra tipos ausentes del código (un tipo retirado se marca a mano para no
    romper conexiones históricas). Devuelve cuántos tipos procesó (para logs).
    """
    from sqlalchemy import text

    from core.db.session import get_session

    try:
        async with get_session() as session:
            for ctype in CONNECTION_TYPES:
                await session.execute(
                    text(
                        "select upsert_connection_type("
                        ":id, :category, :channel, :label, :provider, :icon, :description, "
                        "cast(:credentials_schema as jsonb), :external_id_key, "
                        ":produces_conversations, :available, :setup_kind, :sort_order)"
                    ),
                    {
                        "id": ctype.id,
                        "category": ctype.category,
                        "channel": ctype.channel,
                        "label": ctype.label,
                        "provider": ctype.provider,
                        "icon": ctype.icon,
                        "description": ctype.description,
                        "credentials_schema": json.dumps(ctype.credentials_schema),
                        "external_id_key": ctype.external_id_key,
                        "produces_conversations": ctype.produces_conversations,
                        "available": ctype.available,
                        "setup_kind": ctype.setup_kind,
                        "sort_order": ctype.sort_order,
                    },
                )
            await session.commit()
        return len(CONNECTION_TYPES)
    except Exception as exc:  # tabla/función ausente antes de migrar: no tumbar el arranque
        log.warning("connection_types_sync_failed", error=type(exc).__name__)
        return 0


__all__ = [
    "BY_ID",
    "CATEGORY_CALENDAR",
    "CATEGORY_COMMUNICATION",
    "CATEGORY_EMAIL",
    "CATEGORY_LABELS",
    "CATEGORY_ORDER",
    "CATEGORY_PAYMENTS",
    "CONNECTION_TYPES",
    "PLAYGROUND",
    "SETUP_MANUAL",
    "SETUP_WIZARD",
    "TELEGRAM",
    "WEBCHAT",
    "WHATSAPP_META",
    "WHATSAPP_TWILIO",
    "ConnectionType",
    "available_types",
    "available_types_by_category",
    "connection_types",
    "disponible_para",
    "external_id_for",
    "get_connection_type",
    "messaging_type_ids",
    "normalize_credentials",
    "setup_url",
    "sync_connection_types",
    "types_by_category",
]
