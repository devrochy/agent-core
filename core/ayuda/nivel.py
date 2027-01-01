"""Nivel de quien pregunta (ADR-0240 §4): la misma regla de `/help` (`lib/ayuda/acceso.ts` del panel).

Las dos cambian juntas. Función pura: los roles y permisos los resuelve la capa de entrega y los pasa.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

Nivel = Literal["usuario", "administrador"]

NIVELES: tuple[Nivel, ...] = ("usuario", "administrador")
SECCIONES_DE_ADMINISTRADOR = ("collaborators", "settings")


def nivel_de(*, es_plataforma: bool, rol_en_negocio: str | None, permisos: Mapping[str, str | None]) -> Nivel:
    """`administrador` si es de plataforma, dueño, o tiene Equipo o Configuración; si no, `usuario`.

    En `/help` la plataforma ve además las páginas técnicas; esas no están en el paquete de la ayuda.
    """
    if es_plataforma or rol_en_negocio == "owner":
        return "administrador"
    if any(permisos.get(s) for s in SECCIONES_DE_ADMINISTRADOR):
        return "administrador"
    return "usuario"


def alcanza(nivel: Nivel, requerido: str) -> bool:
    """Un nivel desconocido no lo ve nadie: es más seguro ocultar que mostrar por error."""
    return requerido in NIVELES and NIVELES.index(nivel) >= NIVELES.index(requerido)
