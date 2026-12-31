"""Tareas programadas de un pack.

El pack marca la función; el horario y la ficha que ve el panel están en su `pack.json` (`manifiesto.py`). Aquí solo se
anota la declaración: el core arma con ella la tarea de Celery (`core.tasks.decorators.registrar_tareas_de_packs`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from types import MappingProxyType

Tarea = Callable[[], Awaitable[None]]

_declaradas: dict[str, tuple[str, Tarea]] = {}


def tarea_programada(pack_id: str) -> Callable[[Tarea], Tarea]:
    """Declara `<pack_id>.<función>`. Ese nombre es el de la entrada en `pack.json` y el de la cola: no lo cambies."""

    def decorador(fn: Tarea) -> Tarea:
        _declaradas[f"{pack_id}.{fn.__name__}"] = (pack_id, fn)
        return fn

    return decorador


def declaradas() -> Mapping[str, tuple[str, Tarea]]:
    """`nombre completo → (pack, función)` de los módulos ya importados."""
    return MappingProxyType(_declaradas)
