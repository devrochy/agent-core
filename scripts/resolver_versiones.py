"""Resuelve los conflictos de versión de pack y de los locks al traer develop a una rama.

Cada cambio de contenido de un pack sube su versión (ADR-0118 §1). Si dos PR del mismo pack están
abiertos a la vez, los dos suben a la misma versión siguiente y chocan en la línea de versión y en los
locks generados. Uso, desde la rama del PR, en medio de `git merge origin/develop` con conflictos:

    python scripts/resolver_versiones.py

1. Los locks generados (`packages/pack-versions.lock.json`, `packages/catalogo-nombres.lock.json`)
   toman la versión de develop y se regeneran al final con sus scripts.
2. En `packages/*/**/module.py` y `packages/*/pyproject.toml`, los bloques en conflicto que solo
   difieren en la línea de versión se resuelven: la versión sube por encima de la de develop con el
   mismo salto que hizo la rama (mayor, menor o parche respecto de la base común), y la nota que la
   rama agregó al comentario de esa línea queda delante del historial de develop.
3. Marca como resueltos (`git add`) los archivos que quedaron sin marcas de conflicto.

Lo demás queda en conflicto, para resolverlo a mano. No commitea. Regenerar los locks importa los
packs: en un worktree, `PYTHONPATH` tiene que apuntar a los packs del worktree (ver skill `abrir-pr`);
el script lo comprueba antes de escribir los locks.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
LOCKS = ("packages/pack-versions.lock.json", "packages/catalogo-nombres.lock.json")
SCRIPTS_LOCKS = ("scripts/pack_versions_lock.py", "scripts/catalogo_nombres_lock.py")
VERSIONADOS_RE = re.compile(r"^packages/[^/]+/(?:pyproject\.toml|[^/]+/module\.py)$")
LINEA_VERSION_RE = re.compile(
    r'^(?P<pre>\s*(?:VERSION|version)\s*=\s*")(?P<v>\d+\.\d+\.\d+)(?P<post>".*)$'
)


@dataclass(frozen=True)
class Bloque:
    nuestro: list[str]
    base: list[str] | None
    suyo: list[str]


def leer_bloques(texto: str) -> list[str | Bloque]:
    """Parte un archivo con marcas de conflicto en líneas sueltas y bloques (`merge` o `diff3`)."""
    partes: list[str | Bloque] = []
    lineas = texto.splitlines(keepends=True)
    i = 0
    while i < len(lineas):
        if not lineas[i].startswith("<<<<<<< "):
            partes.append(lineas[i])
            i += 1
            continue
        nuestro: list[str] = []
        base: list[str] | None = None
        suyo: list[str] = []
        destino = nuestro
        i += 1
        while i < len(lineas) and not lineas[i].startswith(">>>>>>> "):
            if lineas[i].startswith("||||||| "):
                base = []
                destino = base
            elif lineas[i].rstrip("\r\n") == "=======":
                destino = suyo
            else:
                destino.append(lineas[i])
            i += 1
        partes.append(Bloque(nuestro, base, suyo))
        i += 1
    return partes


def _version(linea: str) -> tuple[int, int, int]:
    m = LINEA_VERSION_RE.match(linea.rstrip("\r\n"))
    if not m:
        raise ValueError(linea)
    mayor, menor, parche = (int(x) for x in m["v"].split("."))
    return mayor, menor, parche


def subir(
    develop: tuple[int, int, int], base: tuple[int, int, int], rama: tuple[int, int, int]
) -> tuple[int, int, int]:
    """La versión de develop con el mismo salto que la rama hizo sobre la base común."""
    if rama[0] != base[0]:
        return (develop[0] + 1, 0, 0)
    if rama[1] != base[1]:
        return (develop[0], develop[1] + 1, 0)
    return (develop[0], develop[1], develop[2] + 1)


def _texto(v: tuple[int, int, int]) -> str:
    return ".".join(str(x) for x in v)


def _comentario(post: str) -> str:
    """El texto del comentario de la línea (`"  # 2.10: …` → `2.10: …`), o vacío."""
    _, _, resto = post.partition("#")
    return resto.strip()


def unir_comentarios(
    nuestro: str, base: str, suyo: str, v_rama: tuple[int, int, int], v_nueva: tuple[int, int, int]
) -> str | None:
    """La nota que la rama agregó, renumerada, delante del historial de develop. None si no se puede."""
    if nuestro == base:
        return suyo
    if base and not nuestro.endswith(base):
        return None
    nota = nuestro[: len(nuestro) - len(base)] if base else nuestro + " "
    for viejo, nuevo in (
        (_texto(v_rama), _texto(v_nueva)),
        (
            _texto(v_rama)[: _texto(v_rama).rfind(".")],
            _texto(v_nueva)[: _texto(v_nueva).rfind(".")],
        ),
    ):
        if nota.startswith(viejo + ":"):
            nota = nuevo + nota[len(viejo) :]
            break
    return (nota + suyo).strip()


def resolver_bloque(bloque: Bloque, linea_base: str | None) -> str | None:
    """La línea de versión resuelta, o None si el bloque no es solo de versión."""
    if len(bloque.nuestro) != 1 or len(bloque.suyo) != 1:
        return None
    nuestra, suya = bloque.nuestro[0], bloque.suyo[0]
    if bloque.base is not None:
        if len(bloque.base) != 1:
            return None
        linea_base = bloque.base[0]
    if linea_base is None:
        return None
    m_n, m_s, m_b = (LINEA_VERSION_RE.match(x.rstrip("\r\n")) for x in (nuestra, suya, linea_base))
    if not (m_n and m_s and m_b) or not (m_n["pre"] == m_s["pre"] == m_b["pre"]):
        return None
    v_nueva = subir(_version(suya), _version(linea_base), _version(nuestra))
    comentario = unir_comentarios(
        _comentario(m_n["post"]),
        _comentario(m_b["post"]),
        _comentario(m_s["post"]),
        _version(nuestra),
        v_nueva,
    )
    if comentario is None:
        return None
    post = '"' + (f"  # {comentario}" if comentario else "")
    fin = suya[len(suya.rstrip("\r\n")) :]
    return f"{m_s['pre']}{_texto(v_nueva)}{post}{fin}"


def linea_de_version(texto: str, pre: str | None = None) -> str | None:
    for linea in texto.splitlines(keepends=True):
        m = LINEA_VERSION_RE.match(linea.rstrip("\r\n"))
        if m and (pre is None or m["pre"] == pre):
            return linea
    return None


def resolver_texto(texto: str, texto_base: str) -> tuple[str, int, int]:
    """Resuelve los bloques de versión. Devuelve el texto nuevo, los resueltos y los que quedan."""
    salida: list[str] = []
    resueltos = pendientes = 0
    for parte in leer_bloques(texto):
        if isinstance(parte, str):
            salida.append(parte)
            continue
        pre = None
        if parte.nuestro and (m := LINEA_VERSION_RE.match(parte.nuestro[0].rstrip("\r\n"))):
            pre = m["pre"]
        linea = resolver_bloque(parte, linea_de_version(texto_base, pre))
        if linea is None:
            pendientes += 1
            salida.append("<<<<<<< HEAD\n")
            salida.extend(parte.nuestro)
            if parte.base is not None:
                salida.append("||||||| base\n")
                salida.extend(parte.base)
            salida.append("=======\n")
            salida.extend(parte.suyo)
            salida.append(">>>>>>> MERGE_HEAD\n")
        else:
            resueltos += 1
            salida.append(linea)
    return "".join(salida), resueltos, pendientes


def git(*args: str, cwd: Path = RAIZ) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def problemas_del_entorno(raiz: Path) -> list[str]:
    """Lo que impide regenerar bien los locks: packs del árbol sin registrar en el venv, o
    registrados desde otro checkout. Los locks salen de `plugin_manager.scan()` (entry points)."""
    codigo = (
        # find_spec ubica el módulo sin ejecutarlo (importarlo registra crons y escribe logs).
        "import importlib.util as u, importlib.metadata as md, json\n"
        "out = {}\n"
        "for ep in md.entry_points(group='agent_core.plugins'):\n"
        "    try:\n"
        "        out[ep.name] = u.find_spec(ep.value.split(':')[0]).origin\n"
        "    except Exception as e:\n"
        "        out[ep.name] = 'ERROR ' + repr(e)\n"
        "print(json.dumps(out))\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", codigo], cwd=raiz, capture_output=True, text=True, check=False
    )
    if r.returncode:
        return [f"no se pudieron leer los entry points: {r.stderr.strip()[-300:]}"]
    registrados: dict[str, str] = json.loads(r.stdout.strip().splitlines()[-1])
    problemas = []
    for pyproject in sorted((raiz / "packages").glob("*/pyproject.toml")):
        eps = (
            tomllib.loads(pyproject.read_text(encoding="utf-8"))
            .get("project", {})
            .get("entry-points", {})
            .get("agent_core.plugins", {})
        )
        for nombre in eps:
            ruta = registrados.get(nombre)
            if ruta is None:
                problemas.append(
                    f"{nombre} no está registrado en el venv: pip install -e {pyproject.parent.relative_to(raiz)}"
                )
            elif ruta.startswith("ERROR") or not Path(ruta).resolve().is_relative_to(
                raiz.resolve()
            ):
                problemas.append(f"{nombre} no se importa desde este árbol ({ruta})")
    return problemas


def _mostrar(raiz: Path, ref: str, ruta: str) -> str:
    try:
        return git("show", f"{ref}:{ruta}", cwd=raiz)
    except subprocess.CalledProcessError:
        return ""


def subir_union_limpia(raiz: Path, ruta: str, base_comun: str) -> str | None:
    """Si las dos ramas subieron la versión y git las unió sin conflicto (las dos a la misma
    versión), la sube por encima de la de develop. Devuelve la línea nueva o None."""
    lineas = [
        linea_de_version(_mostrar(raiz, ref, ruta)) for ref in (base_comun, "HEAD", "MERGE_HEAD")
    ]
    b, n, s = lineas
    if not (b and n and s) or n == b or s == b:
        return None
    archivo = raiz / ruta
    texto = archivo.read_text(encoding="utf-8")
    actual = linea_de_version(texto)
    m = LINEA_VERSION_RE.match((actual or "").rstrip("\r\n"))
    if not m or _version(actual or "") != _version(s):
        return None
    v_nueva = subir(_version(s), _version(b), _version(n))
    nueva = (
        f"{m['pre']}{_texto(v_nueva)}{m['post']}{actual[len(actual.rstrip(chr(13) + chr(10))) :]}"
    )
    archivo.write_text(texto.replace(actual, nueva, 1), encoding="utf-8")
    git("add", "--", ruta, cwd=raiz)
    return nueva.strip()


def main(argv: list[str] | None = None, raiz: Path = RAIZ) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sin-locks", action="store_true", help="no regenera los locks (pruebas)")
    args = parser.parse_args(argv)

    if subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        cwd=raiz,
        capture_output=True,
        check=False,
    ).returncode:
        print(
            "No hay un merge en curso: corre esto tras `git merge origin/develop` con conflictos."
        )
        return 1
    en_conflicto = git("diff", "--name-only", "--diff-filter=U", cwd=raiz).split()
    base_comun = git("merge-base", "HEAD", "MERGE_HEAD", cwd=raiz).strip()

    quedan: list[str] = []
    # Las dos ramas subieron a la misma versión: git no marca conflicto, pero la versión se repite.
    tocados = set(git("diff", "--name-only", base_comun, "HEAD", cwd=raiz).split()) & set(
        git("diff", "--name-only", base_comun, "MERGE_HEAD", cwd=raiz).split()
    )
    for ruta in sorted(tocados - set(en_conflicto)):
        if VERSIONADOS_RE.match(ruta) and (linea := subir_union_limpia(raiz, ruta, base_comun)):
            print(f"{ruta}: las dos ramas subieron a la misma versión; queda {linea}")
    for ruta in en_conflicto:
        if ruta in LOCKS:
            git("checkout", "--theirs", "--", ruta, cwd=raiz)
            print(f"{ruta}: la de develop; se regenera al final")
            continue
        if not VERSIONADOS_RE.match(ruta):
            quedan.append(ruta)
            continue
        archivo = raiz / ruta
        try:
            texto_base = git("show", f"{base_comun}:{ruta}", cwd=raiz)
        except subprocess.CalledProcessError:
            texto_base = ""
        nuevo, resueltos, pendientes = resolver_texto(
            archivo.read_text(encoding="utf-8"), texto_base
        )
        archivo.write_text(nuevo, encoding="utf-8")
        if pendientes:
            quedan.append(ruta)
            print(f"{ruta}: {resueltos} bloque(s) de versión resueltos; {pendientes} quedan a mano")
        else:
            git("add", "--", ruta, cwd=raiz)
            print(f"{ruta}: versión resuelta: {(linea_de_version(nuevo) or '').strip()}")

    if not args.sin_locks:
        if quedan and any(VERSIONADOS_RE.match(r) for r in quedan):
            print(
                "Quedan conflictos de versión: resuélvelos y vuelve a correr el script para los locks."
            )
        elif problemas := problemas_del_entorno(raiz):
            print("No regenero los locks: saldrían con los packs equivocados.")
            for problema in problemas:
                print(f"  - {problema}")
            print(
                "En un worktree: export PYTHONPATH=$PWD:$(ls -d $PWD/packages/*/ | tr '\\n' :) "
                "y vuelve a correrlo."
            )
            return 1
        else:
            for script, lock in zip(SCRIPTS_LOCKS, LOCKS, strict=True):
                r = subprocess.run(
                    [sys.executable, script], cwd=raiz, capture_output=True, text=True, check=False
                )
                print((r.stdout + r.stderr).strip())
                if r.returncode:
                    return 1
                git("add", "--", lock, cwd=raiz)

    if quedan:
        print("A mano: " + ", ".join(quedan))
        return 1
    print("Sin conflictos. Revisa el diff y commitea el merge.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
