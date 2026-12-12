"""Verificación de Cloudflare Turnstile (`siteverify`), una sola para todo el core y los packs.

Antes había una copia en el intake de leads (`core/leads/intake.py`) y otra en el chat web (`core/api/routers/web_chat.py`).
Falla cerrado: sin token, con error de red o con una respuesta que no es JSON, el resultado es `False`.

`hostnames` y `action` son opcionales y SOLO endurecen: con ellos, además de `success`, la respuesta de Cloudflare debe
traer un `hostname` de la lista y la `action` esperada (un token emitido para otra página no vale). Sin ellos la conducta
es la de siempre. La salida a red va por `plugin_http` (ADR-0052), acotada al host de Cloudflare (anti-SSRF).
"""

from __future__ import annotations

from collections.abc import Collection
from urllib.parse import urlparse

from core.mcp.types import plugin_http
from core.shared.logger import get_logger

log = get_logger(__name__)

TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
NETWORK = ("challenges.cloudflare.com",)
TURNSTILE_TIMEOUT = 8.0


def hostname_de(origen: str) -> str:
    """El host de un origen escrito como URL (`https://a.com/x`) o como dominio (`a.com`), en minúsculas."""
    crudo = (origen or "").strip().lower()
    if not crudo:
        return ""
    return (urlparse(crudo if "//" in crudo else f"//{crudo}").hostname or "").strip(".")


async def verificar(
    token: str,
    secret: str,
    ip: str | None,
    *,
    hostnames: Collection[str] | None = None,
    action: str | None = None,
) -> bool:
    """¿Es válido el token? Con `hostnames`/`action`, también debe coincidir el host y la acción que Cloudflare devuelve."""
    if not token:
        return False
    result = await plugin_http(NETWORK).request(
        "POST",
        TURNSTILE_VERIFY_URL,
        data={"secret": secret, "response": token, "remoteip": ip or ""},
        timeout=TURNSTILE_TIMEOUT,
    )
    if "error" in result:
        log.warning("turnstile_verify_error", error=result["error"])
        return False
    data = result["data"]
    if not isinstance(data, dict) or not data.get("success"):
        return False
    if hostnames is not None:
        permitidos = {h for h in (hostname_de(x) for x in hostnames) if h}
        if hostname_de(str(data.get("hostname") or "")) not in permitidos:
            log.warning("turnstile_hostname_no_permitido")
            return False
    if action is not None and data.get("action") != action:
        log.warning("turnstile_action_distinta")
        return False
    return True
