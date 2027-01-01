"""Contenido de la ayuda: publicar una versión de la wiki y leer la vigente (HU-AYU-03, ADR-0240 §2).

El paquete lo genera el repositorio privado de la wiki y llega por la API del master. Cada proceso guarda el índice de
la versión vigente en memoria y comprueba cada `COMPROBAR_CADA_S` si cambió: publicar no pide desplegar ni reiniciar.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import select, text, update

from core.ayuda.buscador import Indice, Seccion
from core.ayuda.nivel import Nivel
from core.ayuda.selector import Selector
from core.db.models import AyudaContenido
from core.db.session import get_session
from core.shared.logger import get_logger

log = get_logger(__name__)

COMPROBAR_CADA_S = 30.0
MARCA_DE_SUPUESTO = "[SUPUESTO"
_CANDADO = "ayuda_contenido"

Texto = Annotated[str, StringConstraints(min_length=1, max_length=300)]


# ------------------------------------------------------------------------------------ paquete
class SeccionDelPaquete(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Texto
    # Con esto se arma el enlace a `/help`: solo una ruta relativa, sin esquema ni «..».
    slug: Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]+(/[a-z0-9-]+)*$", max_length=200)]
    ancla: Annotated[str, StringConstraints(pattern=r"^[\w-]*$", max_length=200)]
    pagina: Texto
    titulo: Texto
    acceso: Nivel = Field(description="Una sección `tecnico` invalida el paquete completo.")
    texto: Annotated[str, StringConstraints(min_length=1, max_length=20_000)]

    @model_validator(mode="after")
    def _coherente(self) -> Self:
        if not re.fullmatch(re.escape(f"{self.slug}#{self.ancla}") + r"(~\d+)?", self.id):
            raise ValueError("el id no corresponde al slug y al ancla")
        if MARCA_DE_SUPUESTO in self.titulo or MARCA_DE_SUPUESTO in self.texto:
            raise ValueError("la sección trae un [SUPUESTO] sin confirmar")
        return self


class Paquete(BaseModel):
    """Lo que genera `tools/generar_paquete_ayuda.py` en el repositorio de la wiki."""

    model_config = ConfigDict(extra="forbid")

    formato: Literal[1]
    sinonimos: list[list[Texto]] = Field(default_factory=list, max_length=500)
    secciones: list[SeccionDelPaquete] = Field(min_length=1, max_length=5000)

    @model_validator(mode="after")
    def _ids_unicos(self) -> Self:
        if len({s.id for s in self.secciones}) != len(self.secciones):
            raise ValueError("hay secciones con el mismo id")
        return self

    def sha256(self) -> str:
        canonico = json.dumps(self.model_dump(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonico.encode()).hexdigest()


# --------------------------------------------------------------------------------- publicación
@dataclass(frozen=True, slots=True)
class Version:
    version: int
    secciones_total: int
    vigente: bool
    publicado_en: datetime


_COLUMNAS = (
    AyudaContenido.version,
    AyudaContenido.secciones_total,
    AyudaContenido.vigente,
    AyudaContenido.publicado_en,
)


async def publicar(paquete: Paquete, admin_id: uuid.UUID) -> tuple[Version, bool]:
    """Deja vigente este contenido. `(versión, creada)`: si ya se había publicado igual, reutiliza esa versión."""
    huella = paquete.sha256()
    async with get_session() as session:
        await _bloquear(session)
        existente = (
            await session.execute(select(AyudaContenido.version).where(AyudaContenido.sha256 == huella))
        ).scalar_one_or_none()
        if existente is None:
            fila = AyudaContenido(
                paquete=paquete.model_dump(),
                sha256=huella,
                secciones_total=len(paquete.secciones),
                publicado_por=admin_id,
            )
            session.add(fila)
            await session.flush()
        version = await _dejar_vigente(session, fila.version if existente is None else existente)
    log.info("ayuda_contenido_publicado", version=version.version, admin_id=str(admin_id), nueva=existente is None)
    return version, existente is None


async def activar(version: int, admin_id: uuid.UUID) -> Version | None:
    """Vuelve a una versión ya publicada. `None` si no existe; la vigente no cambia."""
    async with get_session() as session:
        await _bloquear(session)
        if await session.scalar(select(AyudaContenido.version).where(AyudaContenido.version == version)) is None:
            return None
        activada = await _dejar_vigente(session, version)
    log.info("ayuda_contenido_activado", version=version, admin_id=str(admin_id))
    return activada


async def versiones(limite: int = 50) -> list[Version]:
    async with get_session() as session:
        filas = await session.execute(select(*_COLUMNAS).order_by(AyudaContenido.version.desc()).limit(limite))
        return [Version(*f) for f in filas]


async def _bloquear(session) -> None:
    # Dos publicaciones a la vez: la segunda espera en vez de chocar con el índice único de la vigente.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:c, 0))"), {"c": _CANDADO})


async def _dejar_vigente(session, version: int) -> Version:
    tabla = AyudaContenido
    await session.execute(update(tabla).where(tabla.vigente, tabla.version != version).values(vigente=False))
    await session.execute(update(tabla).where(tabla.version == version).values(vigente=True))
    return Version(*(await session.execute(select(*_COLUMNAS).where(tabla.version == version))).one())


# ------------------------------------------------------------------------------------- lectura
@dataclass(frozen=True)
class Contenido:
    version: int
    indice: Indice
    selector: Selector

    @cached_property
    def por_id(self) -> dict[str, Seccion]:
        return {s.id: s for s in self.indice.secciones}


_vigente: Contenido | None = None
_comprobar_en = 0.0


async def vigente() -> Contenido | None:
    """El contenido vigente, de memoria. `None` si nunca se ha publicado nada.

    Si la base falla y ya había uno cargado, sigue con ese: la wiki de hace un rato sirve más que un error.
    """
    global _vigente, _comprobar_en
    if _vigente is not None and time.monotonic() < _comprobar_en:
        return _vigente
    # Se corre la próxima comprobación antes de esperar a la base: las demás peticiones usan mientras la versión actual.
    _comprobar_en = time.monotonic() + COMPROBAR_CADA_S
    actual = _vigente
    try:
        _vigente = await _cargar(actual)
    except Exception:
        if actual is None:
            raise
        log.warning("ayuda_contenido_no_leido", version=actual.version, exc_info=True)
    return _vigente


async def _cargar(actual: Contenido | None) -> Contenido | None:
    async with get_session() as session:
        version = await session.scalar(select(AyudaContenido.version).where(AyudaContenido.vigente))
        if version is None:
            return None
        if actual is not None and actual.version == version:
            return actual
        paquete = (
            await session.execute(select(AyudaContenido.paquete).where(AyudaContenido.version == version))
        ).scalar_one()
    # Armar el índice toma cerca de medio segundo: en un hilo, para no frenar las demás peticiones.
    indice, selector = await asyncio.to_thread(_preparar, paquete)
    log.info("ayuda_contenido_cargado", version=version, secciones=len(indice.secciones))
    return Contenido(version, indice, selector)


def _preparar(paquete: dict) -> tuple[Indice, Selector]:
    indice = Indice([Seccion(**s) for s in paquete["secciones"]], paquete["sinonimos"])
    return indice, Selector(indice)


def olvidar() -> None:
    """Obliga a releer la versión vigente en la próxima consulta (tras publicar, y en las pruebas)."""
    global _comprobar_en
    _comprobar_en = 0.0
