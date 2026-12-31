"""La deuda de capas solo baja y ningún pack o canal queda fuera de las reglas (`.importlinter`, ADR-0237)."""

from __future__ import annotations

import configparser
from pathlib import Path

import pytest

_RAIZ = Path(__file__).resolve().parent.parent
_PREFIJO = "importlinter:contract:"

# Imports que ya rompían las capas el 2026-12-31. Baja el número cuando quites líneas; subirlo es aceptar
# deuda nueva y lo decide el dueño (ADR-0237).
TOPES = {"capas-del-core": 179, "packs-sin-entrega": 20}


@pytest.fixture(scope="module")
def reglas() -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    cfg.read(_RAIZ / ".importlinter", encoding="utf-8")
    return cfg


def _lista(cfg: configparser.ConfigParser, seccion: str, campo: str) -> list[str]:
    return [ln.strip() for ln in cfg[seccion][campo].splitlines() if ln.strip() and not ln.strip().startswith("#")]


@pytest.mark.parametrize("contrato", TOPES)
def test_las_excepciones_no_crecen(reglas, contrato):
    excepciones = _lista(reglas, _PREFIJO + contrato, "ignore_imports")
    assert len(excepciones) <= TOPES[contrato], (
        f"`{contrato}` tiene {len(excepciones)} excepciones y el tope es {TOPES[contrato]}. No agregues líneas: "
        "mueve la pieza a su capa, recibe la dependencia por parámetro o usa un registro del core."
    )


def test_las_excepciones_de_capas_son_exactas(reglas):
    """Un comodín en esta lista escondería imports nuevos."""
    assert not [e for e in _lista(reglas, _PREFIJO + "capas-del-core", "ignore_imports") if "*" in e]


def test_todo_pack_y_canal_esta_en_las_reglas(reglas):
    en_disco = {p.parent.name for t in ("pack-*", "channel-*") for p in (_RAIZ / "packages").glob(f"{t}/*/__init__.py")}
    en_disco.discard("tests")
    packs = {m for m in en_disco if m.startswith("pack_")}
    assert packs and en_disco - packs
    assert en_disco <= set(_lista(reglas, "importlinter", "root_packages"))
    assert en_disco == set(_lista(reglas, _PREFIJO + "packs-sin-entrega", "source_modules"))
    assert packs == set(_lista(reglas, _PREFIJO + "pack-independencia", "modules"))
    assert en_disco - packs == set(_lista(reglas, _PREFIJO + "canales-independencia", "modules"))


def test_las_carpetas_con_codigo_del_core_son_paquetes():
    """Sin `__init__.py`, el linter no ve los imports de la carpeta."""
    sin_init = {p.parent.relative_to(_RAIZ).as_posix() for p in (_RAIZ / "core").rglob("*.py") if not (p.parent / "__init__.py").exists()}
    assert not sin_init
