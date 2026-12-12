"""HU-INMO-23 · contrato estático de los contratos de arriendo (sin base de datos).

- `Contrato.estado` solo se asigna en `contratos.py` (única puerta, molde de ADR-0181) y `estado_cobro`, en `contratos.py` y `cobro.py`.
- El pack no importa `pack_subscriptions` (invariante 5): el cobro va por `core.subscriptions`.
- La migración 0008 cumple las reglas de aislamiento y trae el único parcial de «un contrato vigente por inmueble».
- Los estados de la migración son los del modelo.
- La referencia del cobro es `contrato:<id>` y el contrato se crea sin autogestión y con el pack como dueño.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1] / "packages" / "pack-inmobiliario"
PACK = RAIZ / "pack_inmobiliario"
MIGRACION = RAIZ / "alembic" / "versions" / "0008_contratos.py"


def _asignaciones(atributo: str) -> list[tuple[str, int]]:
    ofensores: list[tuple[str, int]] = []
    for archivo in PACK.glob("*.py"):
        arbol = ast.parse(archivo.read_text(encoding="utf-8"))
        for nodo in ast.walk(arbol):
            objetivos = (
                nodo.targets
                if isinstance(nodo, ast.Assign)
                else [nodo.target]
                if isinstance(nodo, ast.AugAssign | ast.AnnAssign)
                else []
            )
            for t in objetivos:
                if isinstance(t, ast.Attribute) and t.attr == atributo:
                    ofensores.append((archivo.name, nodo.lineno))
    return ofensores


def test_solo_contratos_py_asigna_el_estado_del_contrato() -> None:
    # `estado` también existe en Captacion/Inmueble/cargos: se vigila el módulo de contratos y que ningún otro archivo del
    # pack asigne `.estado` sobre un objeto llamado `c`/`contrato`.
    for archivo in PACK.glob("*.py"):
        if archivo.name == "contratos.py":
            continue
        arbol = ast.parse(archivo.read_text(encoding="utf-8"))
        for nodo in ast.walk(arbol):
            if isinstance(nodo, ast.Assign):
                for t in nodo.targets:
                    if (
                        isinstance(t, ast.Attribute)
                        and t.attr in {"estado", "estado_cobro"}
                        and isinstance(t.value, ast.Name)
                        and t.value.id in {"contrato", "c"}
                        and archivo.name != "cobro.py"
                    ):
                        raise AssertionError(f"{archivo.name}:{nodo.lineno} asigna el estado de un contrato")


def test_el_estado_de_cobro_solo_lo_escriben_contratos_y_el_espejo() -> None:
    permitidos = {"contratos.py", "cobro.py", "models.py"}
    assert all(archivo in permitidos for archivo, _ in _asignaciones("estado_cobro"))


def test_el_pack_no_importa_pack_subscriptions() -> None:
    for archivo in PACK.glob("*.py"):
        arbol = ast.parse(archivo.read_text(encoding="utf-8"))
        for nodo in ast.walk(arbol):
            modulos = (
                [nodo.module or ""]
                if isinstance(nodo, ast.ImportFrom)
                else [a.name for a in nodo.names]
                if isinstance(nodo, ast.Import)
                else []
            )
            assert not any(m.startswith("pack_subscriptions") for m in modulos), f"{archivo.name}:{nodo.lineno}"


def test_migracion_0008_cumple_las_reglas_de_aislamiento() -> None:
    texto = MIGRACION.read_text(encoding="utf-8")
    assert "FORCE ROW LEVEL SECURITY" in texto
    assert "nullif(current_setting('app.tenant_id', true), '')::uuid" in texto
    # Sin el docstring del módulo ni los comentarios: lo que queda es lo que ejecuta la migración.
    codigo = re.sub(r"#.*", "", texto.split('"""', 2)[2])
    assert "GRANT SELECT, INSERT, UPDATE" in codigo and "DELETE" not in codigo
    assert 'down_revision = "pack_inmobiliario_0007"' in texto
    # FK compuestas: nunca a un id suelto, y sin FK a tablas de otro pack.
    assert "pack_subscriptions" not in codigo
    assert "uq_pack_inmobiliario_contratos_vigente" in texto
    assert "estado = 'vigente' AND deleted_at IS NULL" in texto
    assert "uq_pack_inmobiliario_contrato_cargos_cargo" in texto


def test_los_estados_de_la_migracion_son_los_del_modelo() -> None:
    from pack_inmobiliario import models

    texto = MIGRACION.read_text(encoding="utf-8")
    for nombre, valores in (
        ("ESTADOS", models.ESTADOS_CONTRATO),
        ("ESTADOS_COBRO", models.ESTADOS_COBRO),
        ("ESTADOS_CARGO", models.ESTADOS_CARGO),
    ):
        encontrado = re.search(rf"^{nombre} = \(([^)]*)\)", texto, re.M)
        assert encontrado is not None
        assert tuple(re.findall(r'"(\w+)"', encontrado.group(1))) == valores


def test_el_cobro_se_crea_sin_autogestion_y_con_el_pack_como_dueno() -> None:
    texto = (PACK / "contratos.py").read_text(encoding="utf-8")
    assert "autogestion=False" in texto and "pack_duenio=PLUGIN_ID" in texto
    assert 'PREFIJO_REFERENCIA = "contrato:"' in texto


def test_el_estado_de_cobro_se_deriva_de_los_cargos() -> None:
    from pack_inmobiliario.cobro import estado_cobro_de

    assert estado_cobro_de([]) == "al_dia"
    assert estado_cobro_de(["pagado"]) == "al_dia"
    assert estado_cobro_de(["pagado", "pendiente"]) == "pendiente"
    assert estado_cobro_de(["pendiente", "vencido"]) == "en_mora"


def test_la_tool_del_canon_no_acepta_ids_del_modelo() -> None:
    """El cliente sale del servidor: el esquema solo admite el código del inmueble (IDOR entre arrendatarios)."""
    from pack_inmobiliario.skills import ArriendoSkill

    (tool,) = ArriendoSkill().get_tools()
    assert tool.name == "inmo_link_canon"
    assert set(tool.parameters["properties"]) == {"codigo_inmueble"}
    assert tool.side_effects and tool.simular is not None
