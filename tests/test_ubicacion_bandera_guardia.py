"""HU-INMO-02: la bandera de la ubicación entrante solo la escribe la ruta master-only; el consumer solo la lee."""

from __future__ import annotations

import ast
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent


def test_nadie_fuera_de_la_ruta_master_escribe_la_bandera() -> None:
    permitidos = {"core/gateway/ubicacion_bandera.py", "core/api/routers/platform.py"}
    lectores = {"core/orchestrator/consumer.py"}
    for ruta in (RAIZ / "core").rglob("*.py"):
        rel = ruta.relative_to(RAIZ).as_posix()
        texto = ruta.read_text(encoding="utf-8")
        importa = "ubicacion_bandera" in texto
        if rel not in permitidos | lectores and importa:
            raise AssertionError(f"{rel} importa la bandera de ubicación entrante")
        if rel in lectores:
            assert "ubicacion_bandera.fijar" not in texto, f"{rel} solo lee la bandera"
        if rel != "core/gateway/ubicacion_bandera.py" and "{canal_ubicacion_entrante}" in texto:
            raise AssertionError(f"{rel} escribe la bandera con SQL")
    arbol = ast.parse((RAIZ / "core/api/routers/platform.py").read_text(encoding="utf-8"))
    rutas = {n.name: n for n in ast.walk(arbol) if isinstance(n, ast.AsyncFunctionDef)}
    for nombre in ("get_ubicacion_entrante", "put_ubicacion_entrante"):
        llamadas = [
            c.func.id if isinstance(c.func, ast.Name) else getattr(c.func, "attr", "")
            for c in sorted(
                (c for st in rutas[nombre].body for c in ast.walk(st) if isinstance(c, ast.Call)),
                key=lambda c: (c.lineno, c.col_offset),
            )
        ]
        assert llamadas[0] == "_require_master_agent_os", f"{nombre}: el guard de master va primero"
    fijar = [
        n for n in ast.walk(arbol)
        if isinstance(n, ast.Attribute) and n.attr == "fijar" and getattr(n.value, "id", "") == "ubicacion_bandera"
    ]
    assert len(fijar) == 1
