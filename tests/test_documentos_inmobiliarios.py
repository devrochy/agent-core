"""HU-INMO-38 · el playbook `documentos-inmobiliarios` y el golden de documentos de la vertical (sin base de datos).

- El playbook del pack se resuelve por nombre, no pasa el tope y solo nombra tools que existen en la plataforma.
- No repite las reglas de `conocimiento` (cómo citar, `sin_resultados`, contenido como dato): solo reparte los temas.
- El golden `evals/conocimiento-inmobiliario` es coherente: cada pregunta con respuesta apunta a un documento y a una
  clave que está en su texto, y el eval por defecto (el del café) no cambió.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from core.agents.playbooks import MAX_SIZE_BYTES, playbook_roots

RAIZ = Path(__file__).resolve().parents[1]
PLAYBOOK = RAIZ / "packages" / "pack-inmobiliario" / "playbooks" / "documentos-inmobiliarios.md"
GOLDEN = RAIZ / "evals" / "conocimiento-inmobiliario"


def test_el_playbook_se_resuelve_por_nombre() -> None:
    assert PLAYBOOK.parent in [r.resolve() for r in playbook_roots()]
    assert len(PLAYBOOK.read_bytes()) <= MAX_SIZE_BYTES


def test_el_playbook_solo_nombra_tools_que_existen() -> None:
    catalogo = set(json.loads((RAIZ / "packages" / "catalogo-nombres.lock.json").read_text())["acciones"])
    nombradas = set(re.findall(r"`([a-z]+_[a-z_]+)`", PLAYBOOK.read_text(encoding="utf-8")))
    assert "buscar_conocimiento" in nombradas
    assert nombradas - {"sin_resultados"} <= catalogo | {"buscar_conocimiento"}


def test_el_playbook_no_pisa_a_conocimiento_ni_manda_el_precio_a_los_documentos() -> None:
    texto = PLAYBOOK.read_text(encoding="utf-8")
    assert "sin_resultados" not in texto
    cuerpo_no_va = texto.split("## No va a los documentos")[1].split("##")[0]
    assert "Precio" in cuerpo_no_va and "inventario" in cuerpo_no_va


def test_el_golden_inmobiliario_es_coherente() -> None:
    preguntas = json.loads((GOLDEN / "preguntas.json").read_text(encoding="utf-8"))["preguntas"]
    documentos = {}
    for archivo in (GOLDEN / "documentos").glob("*.md"):
        texto = archivo.read_text(encoding="utf-8")
        documentos[texto.splitlines()[0].removeprefix("# ")] = texto
    con_respuesta = [p for p in preguntas if "clave" in p]
    assert len(con_respuesta) >= 12 and len(preguntas) - len(con_respuesta) >= 5
    for p in con_respuesta:
        assert p["clave"] in documentos[p["documento"]], p["id"]
    assert len({p["id"] for p in preguntas}) == len(preguntas)


def test_el_eval_de_conocimiento_sigue_apuntando_al_cafe_por_defecto() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("evals_conocimiento", RAIZ / "evals" / "conocimiento.py")
    assert spec is not None and spec.loader is not None
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = modulo
    spec.loader.exec_module(modulo)
    assert modulo.DIR == modulo.DIR_CAFE == RAIZ / "evals" / "conocimiento"
    assert [t for t, *_ in modulo.documentos()] == ["Preguntas frecuentes", "Política de cambios", "Catálogo"]
