"""El chat web como conexión `webchat` (ADR-0115 §4, HU-AOS-11 parte 2).

El widget de un negocio es una fila de `channel_connections` de tipo `webchat`:

- `external_id` es la **clave pública** del widget: aleatoria (`nueva_clave`, 192 bits), generada
  por el servidor, nunca derivada del negocio ni elegida por él. El índice `uq_cc_webchat_key`
  (0071) es global e incluye las borradas: el endpoint público resuelve sin negocio
  (`webchat_resolve`, 0086).
- `active` es "habilitado"; los dominios permitidos y la site key pública de Turnstile van en
  `settings` (`{"allowed_origins": [...], "turnstile_site_key": "..."}`) y el secreto de
  Turnstile, cifrado, en `credentials_encrypted` (`{"turnstile_secret": ...}`). La site key y el
  secreto van juntos: media configuración dejaría el widget sin poder pedir el token.
- Sin cuenta de Meta (`meta_connection_id` NULL), nunca primaria y fuera de las conexiones
  manuales (`connections.ES_MANUAL`): se administra desde Configuración → Chat web.

**Expand con doble escritura.** Hasta el *contract*, `app_settings.web_chat_config` sigue siendo la
fuente de verdad y se escribe igual que antes (con el secreto incluido), así una vuelta atrás del
código sigue sirviendo el widget. Cada guardado sincroniza la conexión desde ese JSON
(`sincronizar`), y el backfill (`conexion_canonica_backfill`) hace lo mismo con los negocios que
lo configuraron antes del despliegue. El endpoint público lee la conexión si existe y si no cae a
`app_settings` (`web_chat_resolve`).

Todo corre dentro del `tenant_scope` del negocio (RLS) y además filtra por `tenant_id`.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import select

from core.billing.canales_del_plan import exigir_alta_de_conexion
from core.db.models import ChannelConnection, utcnow
from core.gateway.connection_types import CATEGORY_COMMUNICATION, WEBCHAT
from core.shared.crypto import get_secret_box
from core.shared.logger import get_logger

log = get_logger(__name__)

PROVEEDOR = "web"
CANAL = "web"
ETIQUETA = "Chat web"

Resultado = Literal["creada", "sincronizada", "ya_estaba", "sin_widget"]

class WidgetDesincronizado(Exception):
    """La conexión `webchat` no coincide con `app_settings.web_chat_config` (otra clave o sin
    widget): no se pausa ni se repara en silencio; lo arregla `backfill-conexiones`."""


class TurnstileIncompleto(Exception):
    """La protección anti-bots necesita site key y secret key: o las dos o ninguna.

    La site key es pública y viaja en `/config`; la secret key nunca sale del backend. Sin la
    site key el widget no puede pedir el token, y con el secreto el POST lo exige: guardar solo
    una de las dos dejaría el chat inutilizable, así que se rechaza."""

    def __init__(self, mensaje: str = "Turnstile necesita site key y secret key.") -> None:
        super().__init__(mensaje)


def nueva_clave() -> str:
    """Clave pública del widget: 24 bytes aleatorios en base64url (192 bits)."""
    return secrets.token_urlsafe(24)


@dataclass(frozen=True)
class ConfigWidget:
    """La configuración del widget, con la misma forma que `app_settings.web_chat_config`."""

    enabled: bool
    key: str
    allowed_origins: list[str] = field(default_factory=list)
    turnstile_site_key: str = ""
    turnstile_secret: str = ""
    connection_id: uuid.UUID | None = None

    def como_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "key": self.key,
            "allowed_origins": list(self.allowed_origins),
            "turnstile_site_key": self.turnstile_site_key,
            "turnstile_secret": self.turnstile_secret,
        }


def _origenes(valor: Any) -> list[str]:
    return [str(o) for o in (valor or []) if o] if isinstance(valor, list) else []


def desde_app_settings(config: dict[str, Any] | None) -> ConfigWidget | None:
    """`app_settings.web_chat_config` → `ConfigWidget`, o None si el negocio nunca guardó el widget."""
    config = config if isinstance(config, dict) else {}
    key = str(config.get("key", "") or "")
    if not key:
        return None
    return ConfigWidget(
        enabled=bool(config.get("enabled")),
        key=key,
        allowed_origins=_origenes(config.get("allowed_origins")),
        turnstile_site_key=str(config.get("turnstile_site_key", "") or "").strip(),
        turnstile_secret=str(config.get("turnstile_secret", "") or "").strip(),
    )


def _secreto(conexion: ChannelConnection) -> str:
    if not conexion.credentials_encrypted:
        return ""
    datos = get_secret_box().decrypt_json(conexion.credentials_encrypted)
    return str(datos.get("turnstile_secret", "") or "")


async def conexion_del_negocio(session: Any, tenant_id: uuid.UUID) -> ChannelConnection | None:
    """La conexión `webchat` viva del negocio (la más antigua: hoy hay a lo sumo una)."""
    return (
        await session.execute(
            select(ChannelConnection)
            .where(
                ChannelConnection.tenant_id == tenant_id,
                ChannelConnection.type_id == WEBCHAT,
                ChannelConnection.deleted_at.is_(None),
            )
            .order_by(ChannelConnection.created_at)
            .limit(1)
            # Releída de la base: tras esperar un candado, el objeto del identity map puede estar viejo.
            .execution_options(populate_existing=True)
        )
    ).scalars().first()


def config_de_conexion(conexion: ChannelConnection) -> ConfigWidget:
    ajustes = conexion.settings if isinstance(conexion.settings, dict) else {}
    return ConfigWidget(
        enabled=bool(conexion.active),
        key=conexion.external_id,
        allowed_origins=_origenes(ajustes.get("allowed_origins")),
        turnstile_site_key=str(ajustes.get("turnstile_site_key", "") or "").strip(),
        turnstile_secret=_secreto(conexion),
        connection_id=conexion.id,
    )


async def leer(session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID) -> ConfigWidget | None:
    """La configuración de la conexión `webchat` `connection_id` del negocio, o None."""
    conexion = (
        await session.execute(
            select(ChannelConnection).where(
                ChannelConnection.tenant_id == tenant_id,
                ChannelConnection.id == connection_id,
                ChannelConnection.type_id == WEBCHAT,
                ChannelConnection.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    return None if conexion is None else config_de_conexion(conexion)


async def secreto_turnstile(session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    """El secreto de Turnstile de la conexión `webchat` viva (vacío si no tiene). Solo lo pide el
    POST del visitante: el resolvedor público dice si existe, nunca su valor."""
    widget = await leer(session, tenant_id, connection_id)
    return widget.turnstile_secret if widget is not None else ""


async def tiene_alguna(session: Any, tenant_id: uuid.UUID) -> bool:
    """¿El negocio tuvo alguna vez una conexión `webchat` (viva o borrada)? Si la tuvo, el
    endpoint público no cae a `app_settings`: un widget borrado no revive por la configuración
    vieja."""
    return (
        await session.execute(
            select(ChannelConnection.id)
            .where(ChannelConnection.tenant_id == tenant_id, ChannelConnection.type_id == WEBCHAT)
            .limit(1)
        )
    ).first() is not None


def _cifrar(secreto: str) -> str | None:
    return get_secret_box().encrypt_json({"turnstile_secret": secreto}) if secreto else None


async def sincronizar(
    session: Any, tenant_id: uuid.UUID, config: ConfigWidget | None, *, aplicar: bool = True
) -> tuple[Resultado, uuid.UUID | None]:
    """Crea la conexión `webchat` del negocio desde la configuración del widget, o la pone al día
    (clave rotada, habilitado, dominios, secreto). Va en la sesión del llamador (el guardado de
    Configuración o el lote del backfill). Con `aplicar=False` solo dice qué haría.

    Devuelve `(resultado, connection_id)`; `connection_id` es None en dry-run si se crearía."""
    if config is None:
        return "sin_widget", None
    actual = await conexion_del_negocio(session, tenant_id)
    if actual is None:
        if not aplicar:
            return "creada", None
        ajustes: dict[str, Any] = {"allowed_origins": list(config.allowed_origins)}
        if config.turnstile_site_key:
            ajustes["turnstile_site_key"] = config.turnstile_site_key
        conexion = ChannelConnection(
            tenant_id=tenant_id,
            channel=CANAL,
            provider=PROVEEDOR,
            type_id=WEBCHAT,
            category=CATEGORY_COMMUNICATION,
            label=ETIQUETA,
            active=config.enabled,
            is_primary=False,
            external_id=config.key,
            credentials_encrypted=_cifrar(config.turnstile_secret),
            settings=ajustes,
        )
        session.add(conexion)
        await session.flush()
        log.info("conexion_webchat_creada", tenant_id=str(tenant_id), connection_id=str(conexion.id))
        return "creada", conexion.id

    try:
        previa = config_de_conexion(actual)
    except Exception:  # el secreto guardado no se descifra (rotación de la clave maestra)
        # `app_settings` manda: se vuelve a cifrar desde ahí, sin tumbar el guardado ni el backfill.
        log.warning("conexion_webchat_secreto_ilegible", tenant_id=str(tenant_id), connection_id=str(actual.id))
        previa = ConfigWidget(enabled=bool(actual.active), key=actual.external_id, turnstile_secret="\0ilegible")
    if (
        previa.enabled,
        previa.key,
        previa.allowed_origins,
        previa.turnstile_site_key,
        previa.turnstile_secret,
    ) == (
        config.enabled,
        config.key,
        list(config.allowed_origins),
        config.turnstile_site_key,
        config.turnstile_secret,
    ):
        return "ya_estaba", actual.id
    if aplicar:
        actual.active = config.enabled
        actual.external_id = config.key
        if previa.turnstile_secret != config.turnstile_secret:
            actual.credentials_encrypted = _cifrar(config.turnstile_secret)
        # Se fusiona: `settings` es de la conexión y otras HU pueden guardar ahí sus claves.
        ajustes = dict(actual.settings or {}) | {"allowed_origins": list(config.allowed_origins)}
        if config.turnstile_site_key:
            ajustes["turnstile_site_key"] = config.turnstile_site_key
        else:
            ajustes.pop("turnstile_site_key", None)
        actual.settings = ajustes
        actual.updated_at = utcnow()
        await session.flush()
    return "sincronizada", actual.id


async def guardar_widget(
    session: Any,
    tenant_id: uuid.UUID,
    *,
    enabled: bool,
    allowed_origins: list[str],
    rotar_clave: bool = False,
    turnstile_site_key: str | None = None,
    turnstile_secret: str | None = None,
) -> tuple[dict[str, Any], Resultado, uuid.UUID | None]:
    """Guarda el widget en `app_settings.web_chat_config` y, en la misma sesión, en la conexión
    `webchat` (doble escritura hasta el *contract*). La clave la genera el servidor si no hay o si
    se pide rotarla. Si la conexión es nueva, le pone las instancias de agentes cuando el negocio
    ya las tiene (HU-AOS-11 parte 2). La usan `PUT /settings/web-chat` y el centro de pruebas
    (HU-QA-09); permisos y validación de entrada quedan en el llamador.

    `turnstile_site_key` y `turnstile_secret` con `None` significan "no tocar"; `""` borra. La
    protección anti-bots exige las dos: guardar una sola deja el widget inutilizable y se rechaza
    con `TurnstileIncompleto` (el llamador lo traduce a 422)."""
    from core.agents.instancias import instancias_de_conexion_nueva
    from core.db.models import AppSettings

    # El mismo candado que la pausa de la consola (`establecer_habilitado`).
    app_settings = await _app_settings_bloqueado(session, tenant_id)
    if app_settings is None:
        app_settings = AppSettings(tenant_id=tenant_id)
        session.add(app_settings)
    actual = await conexion_del_negocio(session, tenant_id)
    config = dict(app_settings.web_chat_config or {})
    if not config.get("key") or rotar_clave:
        # La genera el servidor (nunca el panel): aleatoria, 192 bits (ADR-0115 §4).
        config["key"] = nueva_clave()
    config["enabled"] = bool(enabled)
    config["allowed_origins"] = list(allowed_origins)
    if turnstile_site_key is not None:
        site_key = turnstile_site_key.strip()
        if site_key:
            config["turnstile_site_key"] = site_key
        else:
            config.pop("turnstile_site_key", None)
    if turnstile_secret is not None:
        secreto = turnstile_secret.strip()
        if secreto:
            config["turnstile_secret"] = secreto
        else:
            config.pop("turnstile_secret", None)

    # Solo se valida cuando el llamador toca Turnstile: los guardados que no lo mencionan (p.
    # ej. el centro de pruebas o cambiar solo los dominios) conservan el estado que haya, aunque
    # venga incompleto de una versión anterior. La conexión puede tener el secreto ya cifrado
    # aunque `app_settings` no lo traiga; para validar el par se mira también la conexión, salvo
    # que el llamador acabe de borrar ese lado.
    if turnstile_site_key is not None or turnstile_secret is not None:
        site_key = str(config.get("turnstile_site_key", "") or "").strip()
        if not site_key and turnstile_site_key is None and actual is not None:
            site_key = (
                str((actual.settings or {}).get("turnstile_site_key", "") or "").strip()
            )
        secreto = str(config.get("turnstile_secret", "") or "").strip()
        if not secreto and turnstile_secret is None and actual is not None:
            secreto = "presente" if actual.credentials_encrypted else ""
        if bool(site_key) != bool(secreto):
            raise TurnstileIncompleto()

    if enabled and (actual is None or not actual.active):
        # Habilitar el widget (nuevo o pausado) es un alta para el plan (ADR-0208 §8-9, HU-BILL-19): exige
        # `web` en el plan y el tope `conexiones` antes de escribir nada. No va en `sincronizar`, que
        # también usa el backfill (reconstruye lo que el negocio ya tenía).
        await exigir_alta_de_conexion(session, tenant_id, CANAL)
    app_settings.web_chat_config = config
    resultado, conexion = await sincronizar(session, tenant_id, desde_app_settings(config))
    if resultado == "creada" and conexion is not None:
        await instancias_de_conexion_nueva(session, tenant_id, conexion)
    return config, resultado, conexion


async def agregar_origenes(session: Any, tenant_id: uuid.UUID, origenes: list[str]) -> list[str]:
    """Agrega sitios permitidos al widget que el negocio ya tiene, sin quitar ninguno ni tocar lo demás (la tienda
    virtual, HU-TDA-05). Devuelve los que agregó. Sin widget, o desincronizado, no hace nada: no se crea ni se repara."""
    app_settings = await _app_settings_bloqueado(session, tenant_id)
    actual = await conexion_del_negocio(session, tenant_id)
    if app_settings is None or actual is None:
        return []
    config = dict(app_settings.web_chat_config or {})
    if config.get("key") != actual.external_id:
        log.warning("conexion_webchat_desincronizada", tenant_id=str(tenant_id), connection_id=str(actual.id))
        return []
    previos = _origenes(config.get("allowed_origins"))
    vistos = {o.rstrip("/").lower() for o in previos}
    nuevos = [o for o in dict.fromkeys(origenes) if o.rstrip("/").lower() not in vistos]
    if nuevos:
        app_settings.web_chat_config = config | {"allowed_origins": previos + nuevos}
        await sincronizar(session, tenant_id, desde_app_settings(app_settings.web_chat_config))
        log.info("conexion_webchat_origenes_agregados", tenant_id=str(tenant_id), agregados=nuevos)
    return nuevos


async def _app_settings_bloqueado(session: Any, tenant_id: uuid.UUID) -> Any:
    """`app_settings` vivo del negocio con `FOR UPDATE` (read-modify-write de `web_chat_config`)."""
    from core.db.models import AppSettings

    return (
        await session.execute(
            select(AppSettings)
            .where(AppSettings.tenant_id == tenant_id, AppSettings.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def estado_bajo_candado(session: Any, tenant_id: uuid.UUID) -> tuple[uuid.UUID, bool] | None:
    """`(id, active)` de la conexión `webchat` viva, leído con el candado de `app_settings` tomado:
    el estado previo de un guardado de Configuración, para auditar solo si cambia."""
    await _app_settings_bloqueado(session, tenant_id)
    conexion = await conexion_del_negocio(session, tenant_id)
    return None if conexion is None else (conexion.id, bool(conexion.active))


async def establecer_habilitado(
    session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID, *, enabled: bool
) -> bool | None:
    """Pausa o reanuda el chat web desde la consola de conexiones (HU-AOS-23): el mismo
    interruptor que Configuración → Chat web. Escribe `app_settings.web_chat_config.enabled` (la
    fuente de verdad hasta el *contract*) y, en la misma sesión, `channel_connections.active` vía
    `sincronizar`; no toca la clave, los dominios ni el secreto.

    Devuelve el estado previo o None si `connection_id` no es la conexión `webchat` viva del
    negocio. Si `app_settings` no tiene el widget de esa conexión (dato roto: todo camino lo
    escribe antes), falla cerrado con `WidgetDesincronizado` en vez de repararlo en silencio."""
    # Primero el candado de `app_settings` (el mismo orden que `guardar_widget`) y después la
    # conexión, releída: un guardado de Configuración que confirmó mientras esperábamos no deja un
    # estado previo obsoleto ni una sincronización a medias.
    app_settings = await _app_settings_bloqueado(session, tenant_id)
    actual = await conexion_del_negocio(session, tenant_id)
    if actual is None or actual.id != connection_id:
        return None
    previo = bool(actual.active)
    config = dict((app_settings.web_chat_config if app_settings is not None else None) or {})
    if app_settings is None or config.get("key") != actual.external_id:
        log.warning("conexion_webchat_desincronizada", tenant_id=str(tenant_id), connection_id=str(connection_id))
        raise WidgetDesincronizado(str(connection_id))
    if enabled and not previo:
        await exigir_alta_de_conexion(session, tenant_id, CANAL)  # reanudar es un alta (HU-BILL-19)
    config["enabled"] = bool(enabled)
    app_settings.web_chat_config = config
    await sincronizar(session, tenant_id, desde_app_settings(config))
    log.info(
        "conexion_webchat_habilitado",
        tenant_id=str(tenant_id),
        connection_id=str(connection_id),
        enabled=bool(enabled),
    )
    return previo


__all__ = [
    "CANAL",
    "PROVEEDOR",
    "ConfigWidget",
    "TurnstileIncompleto",
    "WidgetDesincronizado",
    "agregar_origenes",
    "conexion_del_negocio",
    "config_de_conexion",
    "desde_app_settings",
    "establecer_habilitado",
    "estado_bajo_candado",
    "guardar_widget",
    "leer",
    "nueva_clave",
    "secreto_turnstile",
    "sincronizar",
    "tiene_alguna",
]
