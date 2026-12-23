"""El asistente de la tienda: un botón que abre el chat web que el negocio ya tiene (HU-TDA-05, ADR-0235).

- **No crea un chat.** Usa la conexión `webchat` del negocio, con su clave, su Turnstile y su agente.
- **Publicar con el asistente encendido abre ese chat al público**: agrega a sus sitios permitidos el de la tienda, que
  incrusta la página, y el de la landing, que la sirve y desde donde salen los mensajes. No quita ninguno.
- **El botón solo se muestra si el chat va a responder.** Se revisa en cada visita: el dueño puede apagar el chat o
  quitar un sitio después de publicar.
"""

from __future__ import annotations

import uuid
from typing import Any
from urllib.parse import quote, urlsplit

from core.billing.enforcement import is_tenant_operational
from core.config import get_settings
from core.gateway import chat_web_conexion

from . import direccion


def _origen(url: str) -> str:
    partes = urlsplit(url)
    return f"{partes.scheme}://{partes.netloc}"


def sitios(subdominio: str) -> list[str]:
    """Los orígenes que el chat debe admitir para abrir dentro de esta tienda."""
    return [_origen(direccion.url_de(subdominio)), _origen(get_settings().landing_base_url)]


async def permitir(session: Any, tenant_id: uuid.UUID, subdominio: str) -> None:
    """Agrega los sitios de la tienda a los permitidos del chat. Sin chat web no hace nada: la tienda se publica igual."""
    await chat_web_conexion.agregar_origenes(session, tenant_id, sitios(subdominio))


async def url_del_chat(session: Any, tenant_id: uuid.UUID, subdominio: str) -> str | None:
    """La página del chat para incrustar, o `None` si hoy no respondería."""
    conexion = await chat_web_conexion.conexion_del_negocio(session, tenant_id)
    if conexion is None or not conexion.active:
        return None
    ajustes = conexion.settings if isinstance(conexion.settings, dict) else {}
    permitidos = {str(o).rstrip("/").lower() for o in ajustes.get("allowed_origins") or []}
    if not {s.lower() for s in sitios(subdominio)} <= permitidos:
        return None
    if conexion.credentials_encrypted and not ajustes.get("turnstile_site_key"):
        return None  # exige un token que la página no puede pedir
    if not await is_tenant_operational(tenant_id):
        return None  # la vitrina sigue abierta (D-SPEC-63-5), pero los mensajes se descartarían
    return f"{get_settings().landing_base_url.rstrip('/')}/w/{quote(conexion.external_id, safe='')}?embed=1"
