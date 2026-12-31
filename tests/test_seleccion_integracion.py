"""Selección de tests de integración por rutas tocadas (scripts/seleccion_integracion.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_RAIZ = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("seleccion_integracion", _RAIZ / "scripts" / "seleccion_integracion.py")
assert _spec and _spec.loader
sel = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sel)


@pytest.fixture()
def arbol(tmp_path: Path):
    tests = tmp_path / "integration"
    tests.mkdir()
    (tests / "test_nucleo_a.py").write_text("import core.db\n")
    (tests / "test_cobro.py").write_text("from core.billing import x\n")
    (tests / "test_pack_cobranza_x.py").write_text("import pack_cobranza\n")
    (tests / "test_otro.py").write_text("import core.leads\n")
    nucleo = tests / "nucleo_aislamiento.txt"
    nucleo.write_text("test_nucleo_a\ntest_inexistente\n")
    return tests, nucleo


def test_cambio_de_core_trae_nucleo_y_tests_que_citan_el_modulo(arbol):
    tests, nucleo = arbol
    assert sel.seleccionar(["core/billing/planes.py"], tests, nucleo) == ["test_cobro", "test_nucleo_a"]


def test_cambio_de_pack_trae_sus_tests(arbol):
    tests, nucleo = arbol
    r = sel.seleccionar(["packages/pack-cobranza/pack_cobranza/jobs.py"], tests, nucleo)
    assert r == ["test_nucleo_a", "test_pack_cobranza_x"]


def test_test_tocado_se_incluye(arbol):
    tests, nucleo = arbol
    assert sel.seleccionar(["tests/integration/test_otro.py"], tests, nucleo) == ["test_nucleo_a", "test_otro"]


@pytest.mark.parametrize(
    "ruta",
    ["alembic/versions/0200_x.py", "pyproject.toml", ".github/workflows/ci.yml", "tests/integration/conftest.py", "cli/main.py"],
)
def test_cambios_transversales_corren_todo(arbol, ruta):
    tests, nucleo = arbol
    assert sel.seleccionar([ruta], tests, nucleo) is None


def test_los_locks_de_packs_no_piden_todo(arbol):
    tests, nucleo = arbol
    r = sel.seleccionar(["packages/pack-versions.lock.json", "packages/pack-cobranza/pyproject.toml"], tests, nucleo)
    assert r == ["test_nucleo_a", "test_pack_cobranza_x"]


def test_otro_json_de_packages_corre_todo(arbol):
    tests, nucleo = arbol
    assert sel.seleccionar(["packages/otro.json"], tests, nucleo) is None
    # El SDK lo usan todos los packs y el core (ADR-0238).
    assert sel.seleccionar(["packages/sdk/agentcore_sdk/plataforma.py"], tests, nucleo) is None


def test_modulo_transversal_corre_todo(arbol, monkeypatch):
    tests, nucleo = arbol
    monkeypatch.setattr(sel, "MAX_TESTS_POR_MODULO", 0)
    assert sel.seleccionar(["core/billing/planes.py"], tests, nucleo) is None


def test_solo_docs_trae_solo_el_nucleo(arbol):
    tests, nucleo = arbol
    assert sel.seleccionar(["docs/x.md"], tests, nucleo) == ["test_nucleo_a"]
