"""El manifiesto del pack: `pack_<x>/pack.json`. Lo que el core tiene que saber del pack sin importar su código.

Hoy lleva las tareas programadas. Cada campo nuevo entra con el primer pack que lo use.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

ARCHIVO = "pack.json"


class TareaProgramada(BaseModel):
    """Ficha de una tarea que recorre los negocios con el pack. El dueño la ve en Automatizaciones (ADR-0201)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Nombre de la función marcada con `@tarea_programada`.
    nombre: str = Field(pattern=r"^[a-z][a-z0-9_]{2,60}$")
    modulo: str = Field(min_length=1, max_length=40)
    etiqueta: str = Field(min_length=1, max_length=80)
    descripcion: str = Field(min_length=1, max_length=300)
    # Expresión de 5 campos, en UTC.
    horario: str = Field(min_length=9, max_length=60)
    # Toca dinero o escribe a clientes: el panel pide una confirmación reforzada.
    sensible: bool = False
    escribe_a_clientes: bool = False
    # El negocio la puede apagar.
    configurable: bool = False


class ManifiestoDelPack(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^pack_[a-z0-9_]{1,40}$")
    tareas_programadas: Annotated[tuple[TareaProgramada, ...], Field(max_length=20)] = ()


def leer(ruta: Path) -> ManifiestoDelPack:
    """Lanza `ValueError` si el archivo no es un manifiesto válido o si su `id` no es el del paquete que lo trae."""
    try:
        manifiesto = ManifiestoDelPack.model_validate(json.loads(ruta.read_text(encoding="utf-8")))
    except ValueError as exc:
        raise ValueError(f"{ruta}: {exc}") from exc
    if manifiesto.id != ruta.parent.name:
        raise ValueError(f"{ruta}: el id {manifiesto.id!r} no es el del paquete {ruta.parent.name!r}")
    return manifiesto
