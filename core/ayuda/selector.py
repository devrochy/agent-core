"""Qué secciones lee el modelo que responde (HU-AYU-03, ADR-0240 §3).

El modelo elige desde la lista de títulos, porque quien pregunta casi nunca usa las palabras de la wiki; la búsqueda por
palabras completa lo que falte y es el respaldo si el modelo no contesta. Aquí no se llama a nadie: esto arma lo que se
le envía y entiende lo que devuelve.

El texto de la lista es siempre el mismo para un nivel: va al principio y el proveedor lo cobra como caché.
"""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel, Field

from core.ayuda.buscador import Indice, Seccion
from core.ayuda.nivel import NIVELES, Nivel, alcanza

PLAYBOOK = "ayuda-elegir-secciones"
MAX_ELEGIDAS = 5
MAX_SECCIONES = 8


class Eleccion(BaseModel):
    """Lo que devuelve el modelo: números de la lista que recibió. Es dato no confiable."""

    secciones: list[int] = Field(max_length=50)


class Selector:
    """Las listas de títulos de una versión de la wiki, una por nivel. Inmutable, como `Indice`."""

    def __init__(self, indice: Indice) -> None:
        self._indice = indice
        self._visibles = {n: tuple(s for s in indice.secciones if alcanza(n, s.acceso)) for n in NIVELES}
        self._listas = {n: _lista(secciones) for n, secciones in self._visibles.items()}

    def lista(self, nivel: Nivel) -> str:
        """Los títulos numerados que ve este nivel. Los de un nivel superior no aparecen ni por nombre."""
        return self._listas[nivel]

    def secciones(self, pregunta: str, nivel: Nivel, eleccion: Eleccion | None) -> list[Seccion]:
        """Hasta ocho secciones: las elegidas primero y después las de la búsqueda por palabras.

        `eleccion` es `None` si el modelo falló. Un número que no está en la lista se ignora.
        """
        visibles = self._visibles[nivel]
        numeros = eleccion.secciones if eleccion else []
        elegidas = list(dict.fromkeys(visibles[n - 1] for n in numeros if 0 < n <= len(visibles)))[:MAX_ELEGIDAS]
        por_palabras = [h.seccion for h in self._indice.buscar(pregunta, nivel)]
        return list(dict.fromkeys([*elegidas, *por_palabras]))[:MAX_SECCIONES]


def _lista(secciones: Sequence[Seccion]) -> str:
    paginas: dict[str, list[str]] = {}
    for n, s in enumerate(secciones, 1):
        paginas.setdefault(s.pagina, []).append(f"{n} {s.titulo}")
    return "\n".join(f"{pagina}: {' · '.join(titulos)}" for pagina, titulos in paginas.items())
