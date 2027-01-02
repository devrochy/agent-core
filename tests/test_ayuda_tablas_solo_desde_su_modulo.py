"""`ayuda_contenido` y `ayuda_avisos` son tablas de sistema sin RLS (ADR-0240): lo que se publique ahí lo leen todos los
negocios. La garantía es que solo las toque `core/ayuda/`, y que publicar solo se invoque desde la ruta del master.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULO = ROOT / "core" / "ayuda"
MODELOS = ROOT / "core" / "db" / "models.py"
RUTA_DEL_MASTER = ROOT / "core" / "api" / "routers" / "platform_ayuda.py"

_TABLAS = re.compile(
    r"\bAyudaContenido\b|\bAyudaAviso\b|\b(?:from|into|update|join)\s+(?:ayuda_contenido|ayuda_avisos)\b", re.IGNORECASE
)
_ESCRITURA = re.compile(r"\bcontenido\.(?:publicar|activar)\(|core\.ayuda\.contenido import [^\n]*\b(?:publicar|activar)\b")


def _archivos():
    for carpeta in ("core", "packages", "plugins", "cli", "scripts"):
        for path in (ROOT / carpeta).rglob("*.py"):
            if not {".venv", "node_modules", "__pycache__", "tests"} & set(path.relative_to(ROOT).parts):
                yield path, path.read_text(encoding="utf-8", errors="ignore")


def test_las_tablas_solo_se_usan_desde_el_modulo_de_ayuda():
    fuera = [
        str(p.relative_to(ROOT))
        for p, texto in _archivos()
        if p != MODELOS and not p.is_relative_to(MODULO) and _TABLAS.search(texto)
    ]
    assert fuera == []


def test_publicar_solo_se_invoca_desde_la_ruta_del_master():
    assert [p for p, texto in _archivos() if _ESCRITURA.search(texto)] == [RUTA_DEL_MASTER]
