"""Las reglas de la superficie de una conversación: se las pregunta a los packs (ADR-0235, HU-TDA-12)."""

from __future__ import annotations

from core.shared.superficie import Superficie, nombre_de
from core.shared.tenant import get_current_tenant_id


def conocida(nombre: str) -> bool:
    """¿Algún pack declara esta superficie?"""
    from core.plugin_manager import plugin_manager

    return any(nombre in m.superficies_de_chat for m in plugin_manager.list_modules())


async def origen(nombre: str, referencia: str) -> str | None:
    """El origen de la página `referencia` si es de ESTE negocio. Dentro de su `tenant_scope`."""
    from core.plugin_manager import plugin_manager

    for modulo in plugin_manager.list_modules():
        if nombre in modulo.superficies_de_chat:
            return await modulo.origen_de_superficie(nombre, referencia)
    return None


async def de_cliente(external_id: str | None) -> Superficie | None:
    """La superficie que rige para este cliente, o `None`: el chat de siempre.

    Un pack que no pudo comprobar si rige responde sus reglas, no `None`; si aun así lanza, el turno falla y se
    reintenta. Ninguno de los dos casos deja pasar lo que la superficie cierra."""
    nombre = nombre_de(external_id)
    if nombre is None:
        return None
    from core.plugin_manager import plugin_manager

    for modulo in plugin_manager.list_modules():
        if nombre not in modulo.superficies_de_chat:
            continue
        reglas = await modulo.reglas_de_superficie(nombre)
        return Superficie(nombre, reglas, get_current_tenant_id()) if reglas is not None else None
    return None
