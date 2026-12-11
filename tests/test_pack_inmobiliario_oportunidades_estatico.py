"""HU-INMO-20 · contrato estático de las oportunidades (sin base de datos).

- `cambiar_etapa` es la única puerta a `Oportunidad.etapa` (molde de ADR-0181): ninguna otra línea del pack la asigna.
- La migración 0006 fuerza la RLS con `nullif`, no da DELETE y tiene el único parcial de la oportunidad abierta.
- Las etapas, los tipos y los motivos de pérdida de la migración son los del modelo y los del core (un solo catálogo).
- El provider de leads no importa el modelo de leads del core (ADR-0193) y sus claves llevan prefijo `inmo_`.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1] / "packages" / "pack-inmobiliario"
PACK = RAIZ / "pack_inmobiliario"
MIGRACION = RAIZ / "alembic" / "versions" / "0006_oportunidades.py"


def test_solo_cambiar_etapa_asigna_la_etapa() -> None:
    ofensores: list[str] = []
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
                if isinstance(t, ast.Attribute) and t.attr == "etapa":
                    if archivo.name == "oportunidades.py" and _dentro_de(arbol, nodo, "cambiar_etapa"):
                        continue
                    ofensores.append(f"{archivo.name}:{nodo.lineno}")
    assert not ofensores, f"La etapa solo se asigna en oportunidades.cambiar_etapa: {ofensores}"


def _dentro_de(arbol: ast.AST, nodo: ast.AST, funcion: str) -> bool:
    return any(
        isinstance(f, ast.AsyncFunctionDef | ast.FunctionDef)
        and f.name == funcion
        and any(n is nodo for n in ast.walk(f))
        for f in ast.walk(arbol)
    )


def test_migracion_0006_cumple_las_reglas_de_aislamiento() -> None:
    texto = MIGRACION.read_text(encoding="utf-8")
    assert 'down_revision = "pack_inmobiliario_0005"' in texto
    assert "FORCE ROW LEVEL SECURITY" in texto and "nullif(current_setting('app.tenant_id', true), '')::uuid" in texto
    assert "GRANT SELECT, INSERT, UPDATE" in texto and "DELETE ON" not in texto.replace("BEFORE UPDATE OR DELETE ON", "")
    assert "CREATE RULE" not in texto.upper()
    assert "uq_pack_inmobiliario_oportunidades_abierta" in texto
    # Todo índice o único empieza por tenant_id.
    for definicion in re.findall(r'op\.create_index\(\s*"[^"]+",\s*\w+,\s*\[([^\]]*)\]', texto):
        assert definicion.split(",")[0].strip() == '"tenant_id"', definicion


def test_catalogos_de_la_migracion_son_los_del_modelo_y_los_del_core() -> None:
    from pack_inmobiliario.models import (
        ETAPAS_OPORTUNIDAD,
        TIPOS_EVENTO_OPORTUNIDAD,
        TIPOS_OPORTUNIDAD,
    )

    from core.leads.catalogo import CODIGOS_DE_MOTIVO

    texto = MIGRACION.read_text(encoding="utf-8")

    def tupla(nombre: str) -> tuple[str, ...]:
        m = re.search(rf"^{nombre} = (\(.*\))$", texto, re.MULTILINE)
        assert m is not None, nombre
        return tuple(ast.literal_eval(m.group(1)))

    assert tupla("TIPOS") == TIPOS_OPORTUNIDAD
    assert tupla("ETAPAS") == ETAPAS_OPORTUNIDAD
    assert tupla("EVENTOS_TIPO") == TIPOS_EVENTO_OPORTUNIDAD
    assert set(tupla("MOTIVOS_PERDIDA")) == set(CODIGOS_DE_MOTIVO)


def test_el_provider_de_leads_respeta_adr_0193() -> None:
    fuente = (PACK / "providers.py").read_text(encoding="utf-8")
    assert "core.db.models import" in fuente and "Lead" not in re.findall(r"from core\.db\.models import ([^\n]+)", fuente)[0]
    assert "core.leads" not in fuente
    from pack_inmobiliario import providers

    claves = {c.key for c in providers.lead_registry._providers["pack_inmobiliario"].columns}
    assert claves == {"inmo_etapa", "inmo_asesor", "inmo_interes"}


def test_cada_tipo_de_oportunidad_tiene_la_operacion_de_asesor() -> None:
    from pack_inmobiliario.models import OPERACIONES_ASESOR, TIPOS_OPORTUNIDAD
    from pack_inmobiliario.oportunidades import OPERACION_DEL_TIPO

    assert set(OPERACION_DEL_TIPO) == set(TIPOS_OPORTUNIDAD)
    assert set(OPERACION_DEL_TIPO.values()) <= set(OPERACIONES_ASESOR)
