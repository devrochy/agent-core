"""Reutiliza en el push a develop lo que la PR ya probó sobre el mismo árbol (ADR-0120, adenda 2026-12-31).

La PR prueba `refs/pull/N/merge`. Si develop no se movió antes del merge, el push a develop tiene
exactamente el mismo árbol de git. Al pasar un job, la PR sube un artifact cuyo nombre lleva ese
árbol; el push lo busca y corre solo lo que faltó.

    registrar <job> [--seleccion ARCHIVO | --completa] --salida ARCHIVO   en la PR, con el job en verde
    buscar <job>                                       imprime el registro del árbol actual, o nada
    resto ARCHIVO                                      argumentos de pytest que faltan, uno por línea

Ante cualquier duda (API caída, registro raro o de un fork) `buscar` no imprime nada y se corre todo.
Solo usa la librería estándar y `gh`: corre antes de preparar el entorno de Python.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

RAIZ = Path(__file__).resolve().parent.parent
TESTS = "tests/integration"
ARCHIVO = "verificado.json"
WORKFLOW = ".github/workflows/ci.yml"


def arbol() -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"], cwd=RAIZ, check=True, capture_output=True, text=True
    ).stdout.strip()


def _gh(ruta: str) -> bytes:
    return subprocess.run(["gh", "api", ruta], check=True, capture_output=True, timeout=60).stdout


def nuevo_registro(job: str, sha_arbol: str, seleccion: str | None, completa: bool) -> dict[str, Any]:
    """`alcance`: `todo` (el job entero), `marcados` (`-m aislamiento`) o `archivos` (la lista)."""
    registro: dict[str, Any] = {"job": job, "arbol": sha_arbol, "alcance": "todo", "archivos": []}
    if completa or job != "integracion":
        return registro
    lineas = (seleccion or "").split()
    if lineas[:1] == ["parcial"]:
        return registro | {"alcance": "archivos", "archivos": lineas[1:]}
    if lineas == ["completa"]:
        return registro | {"alcance": "marcados"}
    raise ValueError("selección vacía o desconocida: no se registra nada")


def es_valido(registro: Any, job: str, sha_arbol: str) -> bool:
    return (
        isinstance(registro, dict)
        and registro.get("job") == job
        and registro.get("arbol") == sha_arbol
        and registro.get("alcance") in {"todo", "marcados", "archivos"}
        and isinstance(registro.get("archivos"), list)
        and (registro["alcance"] != "archivos" or bool(registro["archivos"]))
    )


def buscar(job: str, sha_arbol: str, repo: str) -> dict[str, Any] | None:
    lista = json.loads(_gh(f"repos/{repo}/actions/artifacts?name=verificado-{job}-{sha_arbol}&per_page=20"))
    for art in lista["artifacts"]:
        origen = art.get("workflow_run") or {}
        # Un fork puede subir artifacts con cualquier nombre desde su propia versión del workflow.
        if art["expired"] or not origen.get("id") or origen.get("head_repository_id") != origen.get("repository_id"):
            continue
        run = json.loads(_gh(f"repos/{repo}/actions/runs/{origen['id']}"))
        if run.get("path", "").split("@")[0] != WORKFLOW or run.get("event") != "pull_request":
            continue
        with zipfile.ZipFile(io.BytesIO(_gh(f"repos/{repo}/actions/artifacts/{art['id']}/zip"))) as z:
            registro = json.loads(z.read(ARCHIVO))
        if es_valido(registro, job, sha_arbol):
            return registro
    return None


def resto(registro: dict[str, Any], raiz: Path = RAIZ) -> list[str]:
    """Argumentos de pytest para lo que el registro no cubre. Vacío: no falta nada."""
    if registro["alcance"] == "todo":
        return []
    if registro["alcance"] == "marcados":
        return [TESTS, "-m", "not aislamiento"]
    todos = {p.relative_to(raiz).as_posix() for patron in ("test_*.py", "*_test.py") for p in (raiz / TESTS).rglob(patron)}
    return sorted(todos - set(registro["archivos"]))


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="orden", required=True)
    r = sub.add_parser("registrar")
    r.add_argument("job", choices=["rapido", "integracion"])
    r.add_argument("--seleccion", type=Path)
    r.add_argument("--completa", action="store_true")
    r.add_argument("--salida", type=Path, required=True)
    b = sub.add_parser("buscar")
    b.add_argument("job", choices=["rapido", "integracion"])
    f = sub.add_parser("resto")
    f.add_argument("registro", type=Path)
    a = ap.parse_args(argv)

    if a.orden == "registrar":
        texto = a.seleccion.read_text() if a.seleccion else None
        a.salida.write_text(json.dumps(nuevo_registro(a.job, arbol(), texto, a.completa)))
    elif a.orden == "buscar":
        try:
            registro = buscar(a.job, arbol(), os.environ["GITHUB_REPOSITORY"])
        except Exception as e:  # sin registro confiable se corre todo; nunca se rompe el CI por esto
            print(f"No se pudo buscar lo ya verificado: {type(e).__name__}", file=sys.stderr)
            registro = None
        if registro:
            print(json.dumps(registro))
    else:
        print("\n".join(resto(json.loads(a.registro.read_text()))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
