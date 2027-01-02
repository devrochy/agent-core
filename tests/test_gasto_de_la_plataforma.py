"""Ninguna lectura del gasto compara `eval` o `ayuda` por su cuenta: todas usan la lista única (ADR-0240 §7)."""

from __future__ import annotations

import re
from pathlib import Path

from core.billing.tipos_de_uso import A_CARGO_DE_LA_PLATAFORMA, NO_ES_ACTIVIDAD, NO_SON_TURNOS

ROOT = Path(__file__).resolve().parent.parent
# El veredicto del gate mide su propio tope: solo lo gastado en `eval`.
PERMITIDOS = {"core/releases/veredicto.py", "core/billing/tipos_de_uso.py"}
_COMPARA = re.compile(
    r"kind\s*(?:!=|==|<>|=)\s*(?:EVAL|AYUDA|[\"'](?:eval|ayuda)[\"'])|kind\s+(?i:(?:not\s+)?in)\s*\([^)]*'(?:eval|ayuda)'"
)


def test_la_lista_unica_alimenta_las_otras_dos():
    assert A_CARGO_DE_LA_PLATAFORMA == ("eval", "ayuda")
    assert set(A_CARGO_DE_LA_PLATAFORMA) <= set(NO_ES_ACTIVIDAD) <= set(NO_SON_TURNOS)


def test_nadie_compara_el_tipo_a_mano():
    fuera = []
    for carpeta in ("core", "packages", "plugins"):
        for archivo in (ROOT / carpeta).rglob("*.py"):
            ruta, codigo = str(archivo.relative_to(ROOT)), archivo.read_text(encoding="utf-8")
            if ruta not in PERMITIDOS and "usage" in codigo.lower() and _COMPARA.search(codigo):
                fuera.append(ruta)
    assert fuera == []
