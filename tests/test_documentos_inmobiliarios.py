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


def test_el_playbook_manda_las_reglas_del_inmueble_a_sus_caracteristicas_y_no_a_los_documentos() -> None:
    texto = PLAYBOOK.read_text(encoding="utf-8")
    assert "`inmo_ver_ficha`" in texto and "`caracteristicas`" in texto
    assert "no consta" in texto and "asesor" in texto


def test_la_regla_del_inmueble_sale_de_sus_caracteristicas_estructuradas() -> None:
    """HU-INMO-38 · lo del inmueble, estructurado: el modelo recibe `caracteristicas` como lista verificable, de modo que
    «mascotas» solo está si el inmueble la declara; sin ella la regla no consta (y se ofrece al asesor)."""
    import uuid
    from decimal import Decimal

    from pack_inmobiliario import ficha

    def datos(caracteristicas: tuple[str, ...]) -> dict:
        f = ficha.Ficha(
            id=uuid.uuid4(), codigo="A-001", titulo="Apto", tipo="apartamento", operacion="arriendo", precio_venta=None,
            canon_mensual=Decimal("1500000"), valor_administracion=None, habitaciones=2, banos=Decimal("1"),
            area_m2=Decimal("50"), estrato=3, parqueaderos=0, caracteristicas=caracteristicas, barrio="Centro",
            ciudad="Manizales", descripcion="Se aceptan mascotas", direccion=None, portada_key=None,
        )
        return ficha.para_el_modelo(1, f, con_direccion=False, tiene_portada=False)

    assert "mascotas" in datos(("mascotas", "ascensor"))["caracteristicas"]
    sin = datos(("ascensor",))
    assert "mascotas" not in sin["caracteristicas"]
    assert "mascota" not in str(sin).lower()  # la descripción libre del negocio no llega al modelo (invariante 7)


def test_el_pack_inmobiliario_no_importa_pack_knowledge() -> None:
    """Invariante 5: la vertical no se acopla al pack de conocimiento; solo lo nombra el tipo de agente."""
    codigo = "\n".join(p.read_text(encoding="utf-8") for p in (RAIZ / "packages" / "pack-inmobiliario" / "pack_inmobiliario").glob("*.py"))
    assert not re.search(r"^\s*(from|import)\s+pack_knowledge", codigo, re.M)
