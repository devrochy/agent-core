"""Salida a red de un adaptador real (ADR-0221 §14, HU-FAC-02): URL fija por ambiente y allowlist de hosts exactos.

`ScopedHttp` compara por sufijo: un host `evil.proveedor.com.attacker.net` no entra, pero un dominio compartido en la
allowlist (`herokuapp.com`) abriría la salida a terceros. Este módulo valida la lista del pack y fija las URL base: el
negocio solo escribe credenciales, nunca una URL.
"""

from __future__ import annotations

import re

# Hosts de plataformas multi-inquilino: poner uno en la allowlist abriría la salida a cualquier cliente de esa plataforma.
DOMINIOS_COMPARTIDOS = frozenset(
    {
        "herokuapp.com", "vercel.app", "netlify.app", "github.io", "githubusercontent.com", "cloudfront.net",
        "amazonaws.com", "azurewebsites.net", "appspot.com", "onrender.com", "ngrok.io", "ngrok-free.app", "workers.dev",
        "pages.dev", "fly.dev", "railway.app", "web.app", "firebaseapp.com", "run.app", "cloudfunctions.net",
        "blogspot.com", "wordpress.com", "gitlab.io", "surge.sh", "glitch.me", "repl.co",
    }
)  # fmt: skip
# Sufijos públicos de uno o dos niveles: no son un proveedor.
_TLD_PUBLICOS = frozenset({"com", "net", "org", "co", "io", "app", "dev", "info", "biz", "com.co", "net.co", "org.co", "co.uk"})
_HOST = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def host_exacto_valido(host: str) -> bool:
    """Un host concreto del proveedor: sin comodín, sin esquema ni puerto ni ruta, ni dominio compartido ni TLD público."""
    h = host.strip().lower()
    if h != host or not _HOST.fullmatch(h):
        return False
    if h in _TLD_PUBLICOS:
        return False
    return not any(h == d or h.endswith("." + d) for d in DOMINIOS_COMPARTIDOS)


def allowlist_invalida(hosts: list[str]) -> list[str]:
    """Los elementos de una allowlist que no son hosts exactos de un proveedor (vacía = todo bien)."""
    return [h for h in hosts if not host_exacto_valido(h)]
