"""ADR-0221 · HU-FAC-01 · contrato estático del pack de facturación (sin base de datos).

- Es un pack transversal de la plataforma que se activa sin formulario y declara su sección de permiso.
- Commerce lo declara en `habilidades_transversales` desde el mismo PR que lo crea, y el catálogo es válido.
- El código del pack no lee la configuración global ni el entorno ni guarda datos de un negocio en cachés de módulo
  (§6 e invariante 6).
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

PACK = Path(__file__).resolve().parents[1] / "packages" / "pack-invoicing" / "pack_invoicing"


def _modulos() -> list:  # type: ignore[type-arg]
    from core.plugin_manager import plugin_manager

    return plugin_manager.scan()


def test_el_pack_es_transversal_y_se_activa_sin_formulario() -> None:
    modulo = next(m for m in _modulos() if str(m.id) == "pack_invoicing")
    assert modulo.tipo == "transversal"
    assert modulo.requires_config is False and modulo.config_schema is None
    assert "pack_invoicing:config" in modulo.section_keys


def test_commerce_declara_la_habilidad_y_el_catalogo_es_valido() -> None:
    from core.agents.tipos_de_agente import tipos_de_agente
    from core.kernel.procedures.catalogo import validar_catalogo

    modulos = _modulos()
    ventas = tipos_de_agente(modulos)["ventas"]
    assert "pack_invoicing" in ventas.habilidades_transversales
    assert validar_catalogo(modulos) == []


def test_un_transversal_que_ningun_tipo_declara_haria_fallar_el_catalogo() -> None:
    """La razón de que commerce lo declare en este mismo PR: sin eso la API no arranca (ADR-0221 §1)."""
    from core.kernel.procedures.catalogo import validar_catalogo

    tipo = SimpleNamespace(
        habilidades_transversales=[],
        habilidades_obligatorias=[],
        habilidades_opcionales=[],
        procedimientos_por_defecto=[],
        key="x",
    )

    from unittest.mock import patch

    with patch("core.agents.tipos_de_agente.tipos_de_agente", return_value={"x": tipo}):
        problemas = validar_catalogo(_modulos())
    assert any("pack_invoicing" in p and "ningún tipo" in p for p in problemas)


def _fuentes() -> list[Path]:
    return sorted(PACK.rglob("*.py"))


def test_el_pack_no_lee_config_global_ni_entorno_ni_guarda_datos_en_cachés() -> None:
    assert _fuentes(), "no se encontró el código del pack"
    for ruta in _fuentes():
        arbol = ast.parse(ruta.read_text())
        for nodo in ast.walk(arbol):
            if isinstance(nodo, ast.Attribute):
                assert not (isinstance(nodo.value, ast.Name) and nodo.value.id == "self" and nodo.attr == "config"), (
                    f"{ruta.name}:{nodo.lineno}: usa self.config"
                )
                assert not (isinstance(nodo.value, ast.Name) and nodo.value.id == "os" and nodo.attr in {"environ", "getenv"}), (
                    f"{ruta.name}:{nodo.lineno}: lee el entorno"
                )
            if isinstance(nodo, ast.ImportFrom) and nodo.module in {"core.config"}:
                pytest.fail(f"{ruta.name}:{nodo.lineno}: importa la configuración global")
            if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for deco in nodo.decorator_list:
                    nombre = ast.unparse(deco)
                    assert "lru_cache" not in nombre and "functools.cache" not in nombre and nombre != "cache", (
                        f"{ruta.name}:{nodo.lineno}: caché de módulo"
                    )


def test_la_migracion_es_la_unica_cabeza_de_alembic_del_pack() -> None:
    versiones = sorted((PACK.parent / "alembic" / "versions").glob("*.py"))
    assert [v.name for v in versiones] == [
        "0001_pack_invoicing.py",
        "0002_factura_impuesto_y_motivos.py",
        "0003_entrega_cola.py",
        "0004_numero_publico_del_pedido.py",
        "0005_entrega_en_pagina.py",
    ]
    # Una sola cabeza: cada una cuelga de la anterior y nada cuelga de la última.
    textos = {v.name: v.read_text() for v in versiones}
    assert 'down_revision = "pack_invoicing_0001"' in textos["0002_factura_impuesto_y_motivos.py"]
    assert 'down_revision = "pack_invoicing_0002"' in textos["0003_entrega_cola.py"]
    assert 'down_revision = "pack_invoicing_0003"' in textos["0004_numero_publico_del_pedido.py"]
    assert 'down_revision = "pack_invoicing_0004"' in textos["0005_entrega_en_pagina.py"]
