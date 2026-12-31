"""Reutilización en develop de lo que la PR ya probó (scripts/ci_verificado.py)."""

from __future__ import annotations

import importlib.util
import io
import json
import zipfile
from pathlib import Path

import pytest

_RAIZ = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("ci_verificado", _RAIZ / "scripts" / "ci_verificado.py")
assert _spec and _spec.loader
ver = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ver)

ARBOL = "a" * 40


@pytest.fixture()
def raiz(tmp_path: Path) -> Path:
    d = tmp_path / "tests" / "integration"
    d.mkdir(parents=True)
    for n in ("test_a.py", "test_b.py", "test_c.py", "conftest.py", "_ayuda.py"):
        (d / n).write_text("")
    return tmp_path


def test_parcial_mas_resto_es_toda_la_integracion(raiz):
    reg = ver.nuevo_registro("integracion", ARBOL, "parcial\ntests/integration/test_b.py\n", False)
    falta = ver.resto(reg, raiz)
    assert falta == ["tests/integration/test_a.py", "tests/integration/test_c.py"]
    assert not set(falta) & set(reg["archivos"])


def test_marcados_deja_los_que_no_llevan_la_marca(raiz):
    reg = ver.nuevo_registro("integracion", ARBOL, "completa\n", False)
    assert ver.resto(reg, raiz) == ["tests/integration", "-m", "not aislamiento"]


def test_etiqueta_integracion_completa_no_deja_nada(raiz):
    assert ver.resto(ver.nuevo_registro("integracion", ARBOL, None, True), raiz) == []


def test_un_test_que_la_pr_no_corrio_queda_en_el_resto(raiz):
    reg = ver.nuevo_registro("integracion", ARBOL, "parcial\ntests/integration/test_borrado.py\n", False)
    assert len(ver.resto(reg, raiz)) == 3


@pytest.mark.parametrize("seleccion", [None, "", "otra cosa"])
def test_sin_seleccion_clara_no_se_registra(seleccion):
    with pytest.raises(ValueError):
        ver.nuevo_registro("integracion", ARBOL, seleccion, False)


def _api(monkeypatch, registro, *, fork=False, evento="pull_request", path=".github/workflows/ci.yml", vencido=False):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("verificado.json", json.dumps(registro))
    origen = {"id": 7, "repository_id": 1, "head_repository_id": 2 if fork else 1}

    def gh(ruta: str) -> bytes:
        if ruta.endswith("/zip"):
            return buf.getvalue()
        if "/actions/runs/" in ruta:
            return json.dumps({"event": evento, "path": path}).encode()
        return json.dumps({"artifacts": [{"id": 9, "expired": vencido, "workflow_run": origen}]}).encode()

    monkeypatch.setattr(ver, "_gh", gh)


def test_buscar_acepta_el_registro_de_una_pr_del_repo(monkeypatch):
    reg = ver.nuevo_registro("rapido", ARBOL, None, False)
    _api(monkeypatch, reg)
    assert ver.buscar("rapido", ARBOL, "o/r") == reg


@pytest.mark.parametrize("caso", [{"fork": True}, {"evento": "push"}, {"path": ".github/workflows/otro.yml"}, {"vencido": True}])
def test_buscar_rechaza_origenes_no_confiables(monkeypatch, caso):
    _api(monkeypatch, ver.nuevo_registro("rapido", ARBOL, None, False), **caso)
    assert ver.buscar("rapido", ARBOL, "o/r") is None


@pytest.mark.parametrize(
    "cambio", [{"arbol": "b" * 40}, {"job": "integracion"}, {"alcance": "?"}, {"alcance": "archivos", "archivos": []}]
)
def test_buscar_rechaza_un_registro_que_no_corresponde(monkeypatch, cambio):
    _api(monkeypatch, ver.nuevo_registro("rapido", ARBOL, None, False) | cambio)
    assert ver.buscar("rapido", ARBOL, "o/r") is None


def test_si_la_api_falla_no_imprime_nada(monkeypatch, capsys):
    def falla(_ruta: str) -> bytes:
        raise OSError("sin red")

    monkeypatch.setattr(ver, "_gh", falla)
    monkeypatch.setattr(ver, "arbol", lambda: ARBOL)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    assert ver.main(["buscar", "integracion"]) == 0
    assert capsys.readouterr().out == ""
