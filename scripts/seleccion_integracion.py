"""Elige qué tests de integración corre una PR del nivel rápido (ADR-0120, adenda 2026-11-30).

Entrada: los archivos que cambia la PR (uno por línea, por stdin o como argumentos).
Salida (stdout): `completa` si hay que correr toda la integración marcada `aislamiento`, o
`parcial` seguido de un archivo de test por línea: el núcleo de aislamiento
(`tests/integration/nucleo_aislamiento.txt`), los tests que la PR toca y los que mencionan
los módulos que la PR toca.

Un módulo se menciona cuando un test contiene `core.<módulo>` / `core/<módulo>` (o el nombre
del paquete de un pack o canal). Si un módulo lo mencionan más de `MAX_TESTS_POR_MODULO`
archivos es transversal (db, shared) y se corre todo lo marcado.

Solo usa la librería estándar: corre antes de preparar el entorno de Python.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
TESTS = RAIZ / "tests" / "integration"
NUCLEO = TESTS / "nucleo_aislamiento.txt"

# Un módulo que citan más tests que esto es transversal: no se puede acotar por rutas. Con 465 archivos, los
# módulos grandes (commerce, admin, gateway) van de 100 a 135 y db y shared pasan de 400 (adenda 2026-12-31).
MAX_TESTS_POR_MODULO = 150

# Cambios que afectan a todos los tests o a la base: se corre toda la integración. Los `packages/*.lock.json` no
# cuentan: solo los leen scripts y tests unitarios, y el pack que cambió ya trae sus tests.
_COMPLETA = re.compile(
    r"^(alembic/|alembic\.ini$|pyproject\.toml$|uv\.lock$|\.github/|docker/postgres/"
    r"|scripts/init_db\.py$|scripts/install_plugins\.sh$|scripts/seleccion_integracion\.py$|tests/conftest\.py$"
    r"|tests/integration/(conftest\.py|_[^/]*\.py|nucleo_aislamiento\.txt)$"
    r"|packages/contracts/|packages/sdk/|packages/(?![^/]+\.lock\.json$)[^/]+\.json$|plugins/|cli/)"
)
_TEST = re.compile(r"^tests/integration/(test_[^/]+\.py)$")
_CORE = re.compile(r"^core/([^/.]+)(?:/|\.py$)")
_PAQUETE = re.compile(r"^packages/((?:pack|channel)-[^/]+)/")


def _llaves(cambios: list[str]) -> tuple[set[str], set[str]] | None:
    """Devuelve (tests tocados, regex de módulos tocados), o None si hay que correr todo."""
    tests: set[str] = set()
    patrones: set[str] = set()
    for ruta in cambios:
        if _COMPLETA.match(ruta):
            return None
        if m := _TEST.match(ruta):
            tests.add(m.group(1))
        elif m := _CORE.match(ruta):
            patrones.add(rf"core[./]{re.escape(m.group(1))}\b")
        elif m := _PAQUETE.match(ruta):
            nombre = m.group(1)
            patrones.add(rf"{re.escape(nombre)}\b|{re.escape(nombre.replace('-', '_'))}\b")
    return tests, patrones


def seleccionar(cambios: list[str], tests_dir: Path = TESTS, nucleo: Path = NUCLEO) -> list[str] | None:
    """Lista de archivos de test (nombres) a correr, o None si se corre toda la integración."""
    llaves = _llaves(cambios)
    if llaves is None:
        return None
    tocados, patrones = llaves
    fuentes = {p.name: p.read_text(encoding="utf-8", errors="replace") for p in tests_dir.glob("test_*.py")}
    elegidos = {n for n in nucleo.read_text().split() if f"{n}.py" in fuentes}
    elegidos |= {f"{Path(t).stem}" for t in tocados if t in fuentes}
    for patron in patrones:
        rx = re.compile(patron)
        citan = {n for n, src in fuentes.items() if rx.search(src)}
        if len(citan) > MAX_TESTS_POR_MODULO:
            return None
        elegidos |= {Path(n).stem for n in citan}
    return sorted(elegidos)


def main(argv: list[str]) -> int:
    cambios = [a for a in argv if a] or [ln.strip() for ln in sys.stdin if ln.strip()]
    elegidos = seleccionar(cambios)
    if elegidos is None:
        print("completa")
    else:
        print("parcial")
        for nombre in elegidos:
            print(f"tests/integration/{nombre}.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
