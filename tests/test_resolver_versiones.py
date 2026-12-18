"""`scripts/resolver_versiones.py`: conflictos de versión de pack al traer develop a una rama."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from scripts.resolver_versiones import main, resolver_texto, subir


@pytest.mark.parametrize(
    ("develop", "base", "rama", "esperada"),
    [
        ((0, 24, 0), (0, 23, 1), (0, 24, 0), (0, 25, 0)),
        ((0, 23, 2), (0, 23, 1), (0, 23, 2), (0, 23, 3)),
        ((0, 24, 0), (0, 23, 1), (0, 23, 2), (0, 24, 1)),
        ((1, 0, 0), (0, 23, 1), (1, 0, 0), (2, 0, 0)),
    ],
)
def test_sube_con_el_mismo_salto_de_la_rama(develop, base, rama, esperada) -> None:
    assert subir(develop, base, rama) == esperada


def _conflicto(
    nuestra: str, suya: str, antes: str = "class M:\n", despues: str = "    name = 'x'\n"
) -> str:
    return f"{antes}<<<<<<< HEAD\n{nuestra}\n=======\n{suya}\n>>>>>>> origin/develop\n{despues}"


def test_resuelve_la_linea_de_version_sin_comentario() -> None:
    texto = _conflicto('VERSION = "0.24.0"', 'VERSION = "0.24.0"')
    nuevo, resueltos, pendientes = resolver_texto(texto, 'VERSION = "0.23.1"\n')
    assert (resueltos, pendientes) == (1, 0)
    assert 'VERSION = "0.25.0"\n' in nuevo
    assert "<<<<<<<" not in nuevo


def test_la_nota_de_la_rama_queda_delante_del_historial_de_develop() -> None:
    base = '    version = "2.10.0"  # 2.10: viejo.\n'
    texto = _conflicto(
        '    version = "2.11.0"  # 2.11: lo mío. 2.10: viejo.',
        '    version = "2.11.0"  # 2.11: lo de develop. 2.10: viejo.',
    )
    nuevo, resueltos, _ = resolver_texto(texto, base)
    assert resueltos == 1
    assert '    version = "2.12.0"  # 2.12: lo mío. 2.11: lo de develop. 2.10: viejo.\n' in nuevo


def test_con_diff3_usa_la_base_del_bloque() -> None:
    texto = (
        '<<<<<<< HEAD\nVERSION = "0.3.4"\n||||||| base\nVERSION = "0.3.3"\n=======\n'
        'VERSION = "0.4.0"\n>>>>>>> origin/develop\n'
    )
    nuevo, resueltos, _ = resolver_texto(texto, "")
    assert resueltos == 1
    assert nuevo == 'VERSION = "0.4.1"\n'


def test_un_bloque_que_no_es_solo_de_version_queda_a_mano() -> None:
    texto = _conflicto('VERSION = "0.24.0"\nX = 1', 'VERSION = "0.24.0"\nX = 2')
    nuevo, resueltos, pendientes = resolver_texto(texto, 'VERSION = "0.23.1"\n')
    assert (resueltos, pendientes) == (0, 1)
    assert nuevo.count("<<<<<<<") == 1


def test_un_comentario_que_no_sigue_el_historial_queda_a_mano() -> None:
    texto = _conflicto(
        'VERSION = "0.24.0"  # reescrito', 'VERSION = "0.24.0"  # 0.24: otro. 0.23: viejo.'
    )
    _, resueltos, pendientes = resolver_texto(texto, 'VERSION = "0.23.1"  # 0.23: viejo.\n')
    assert (resueltos, pendientes) == (0, 1)


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    return subprocess.run(
        ["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=False
    ).stdout


@pytest.mark.parametrize(
    ("rama", "develop", "esperada"),
    [
        ("0.2.0", "0.2.0", "0.3.0"),  # misma línea: git une sin conflicto
        ("0.1.1", "0.2.0", "0.2.1"),  # líneas distintas: conflicto
    ],
)
def test_resuelve_un_merge_real_y_deja_lo_demas(
    tmp_path: Path, rama: str, develop: str, esperada: str
) -> None:
    modulo = tmp_path / "packages/pack-x/pack_x/module.py"
    otro = tmp_path / "core/otro.py"
    modulo.parent.mkdir(parents=True)
    otro.parent.mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "develop")
    modulo.write_text('VERSION = "0.1.0"\n')
    otro.write_text("A = 0\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "switch", "-qc", "rama")
    modulo.write_text(f'VERSION = "{rama}"\n')
    otro.write_text("A = 1\n")
    _git(tmp_path, "commit", "-qam", "rama")
    _git(tmp_path, "switch", "-q", "develop")
    modulo.write_text(f'VERSION = "{develop}"\n')
    otro.write_text("A = 2\n")
    _git(tmp_path, "commit", "-qam", "develop")
    _git(tmp_path, "switch", "-q", "rama")
    _git(tmp_path, "merge", "-q", "develop")

    assert main(["--sin-locks"], raiz=tmp_path) == 1  # `core/otro.py` queda a mano
    assert modulo.read_text() == f'VERSION = "{esperada}"\n'
    assert _git(tmp_path, "diff", "--name-only", "--diff-filter=U").split() == ["core/otro.py"]


def test_sin_merge_en_curso_no_toca_nada(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    assert main(["--sin-locks"], raiz=tmp_path) == 1
