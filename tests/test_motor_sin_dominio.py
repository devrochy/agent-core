"""El motor no sabe de packs: lo que es de un dominio lo declara el pack (ADR-0239)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from core.orchestrator.safe_renderer import objetos_de_cierre
from core.plugin_manager import plugin_manager

_RAIZ = Path(__file__).resolve().parent.parent
_PACK = re.compile(r"\bpack_[a-z]+")
# Los ids de ejemplo de los mensajes de error del linter de procedimientos.
_EJEMPLOS = {"core/kernel/procedures/linter.py": {"pack_subscriptions", "pack_payments"}}


def test_los_packs_declaran_lo_que_cierran():
    """La lista que hasta el 2026-12-31 vivía en `cierre_repetido`: quitar una palabra vuelve a repetir la confirmación."""
    plugin_manager.scan()
    assert objetos_de_cierre() >= {"visita", "cita", "pedido", "reserva", "inscripcion", "suscripcion"}
    # Se comparan con el texto sin tildes y en minúsculas: con una tilde no coincidirían nunca.
    assert all(re.fullmatch(r"[a-z]+", o) for o in objetos_de_cierre())


def test_un_plugin_de_un_negocio_no_cambia_las_respuestas_de_los_demas(monkeypatch):
    class Ajeno:
        id = "plugin_ajeno"
        objetos_de_cierre = ("garantia",)

    plugin_manager.scan()
    monkeypatch.setitem(plugin_manager._modules, "plugin_ajeno", Ajeno())
    assert "garantia" not in objetos_de_cierre()


def test_el_motor_no_nombra_packs():
    packs = {m.id for m in plugin_manager.scan()}
    nombrados = {}
    for carpeta in ("orchestrator", "kernel"):
        for archivo in (_RAIZ / "core" / carpeta).rglob("*.py"):
            arbol = ast.parse(archivo.read_text(encoding="utf-8"))
            sueltos = {id(n.value) for n in ast.walk(arbol) if isinstance(n, ast.Expr)}  # docstrings
            ruta = archivo.relative_to(_RAIZ).as_posix()
            for n in ast.walk(arbol):
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in sueltos:
                    if hay := (set(_PACK.findall(n.value)) & packs) - _EJEMPLOS.get(ruta, set()):
                        nombrados[f"{ruta}:{n.lineno}"] = hay
    assert not nombrados, "El motor nombra un pack. Que el pack lo declare en su módulo o al activarse."
