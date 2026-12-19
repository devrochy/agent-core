"""El script que normaliza los superpoderes de pago de los agentes existentes: lo que se puede probar sin base."""

from __future__ import annotations

import importlib.util
from pathlib import Path

RUTA = Path(__file__).parent.parent / "scripts" / "normalizar_superpoderes_de_pago.py"


def _script():  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location("normalizar_superpoderes_de_pago", RUTA)
    assert spec is not None and spec.loader is not None
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def test_la_diferencia_lista_lo_que_se_agrega_y_lo_que_se_quita() -> None:
    antes = {"procedures": [{"id": "a"}, {"id": "b"}]}
    despues = {"procedures": [{"id": "b"}, {"id": "c"}]}
    assert _script()._diferencia(antes, despues) == {"agrega": ["c"], "quita": ["a"]}


def test_sin_procedimientos_no_hay_diferencia() -> None:
    assert _script()._diferencia({}, {}) == {"agrega": [], "quita": []}


def test_la_linea_del_informe() -> None:
    s = _script()
    assert s._linea({"agrega": ["x"], "quita": ["y"]}) == "+x, -y"
    assert s._linea(None) == "sin cambios"
