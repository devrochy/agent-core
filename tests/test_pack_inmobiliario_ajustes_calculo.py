"""HU-INMO-24 · cálculo del incremento del canon, fechas y contrato estático (sin base de datos).

- Vivienda: `canon_nuevo ≤ canon × (1 + IPC)` siempre (Ley 820, art. 20), también con regla pactada mayor y con redondeo.
- Comercial: se aplica la regla pactada sin el tope de vivienda.
- Sin IPC (o regla `ninguno`) no se propone nada: nunca se inventa un tope.
- Los avisos declarados son válidos contra la configuración REAL del pack (el registro los valida al activar).
- Solo `ajustes.py` asigna el estado de un ajuste y el canon de un contrato; la migración 0012 cumple las reglas de aislamiento.
"""

from __future__ import annotations

import ast
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pack_inmobiliario import ajustes
from pack_inmobiliario.ajustes import calcular, siguiente_dia_de_pago, sumar_meses
from pack_inmobiliario.config import InmobiliarioConfig

RAIZ = Path(__file__).resolve().parents[1] / "packages" / "pack-inmobiliario"
PACK = RAIZ / "pack_inmobiliario"
MIGRACION = RAIZ / "alembic" / "versions" / "0012_mora_e_incremento.py"
D = Decimal


# ------------------------------------------------------------------------------------------------ cálculo
def test_vivienda_con_ipc_sube_hasta_el_ipc() -> None:
    r = calcular(uso="vivienda", regla="ipc", puntos=D(0), canon=D("1500000"), ipc=D("5.2"))
    assert r is not None and r.canon_nuevo == D("1578000.00") and r.tope == D("1578000.00")


def test_vivienda_con_regla_mayor_al_ipc_se_acota_al_tope() -> None:
    r = calcular(uso="vivienda", regla="ipc_mas_puntos", puntos=D("3"), canon=D("1500000"), ipc=D("5.2"))
    assert r is not None and r.canon_nuevo == r.tope == D("1578000.00")
    r = calcular(uso="vivienda", regla="fijo_pct", puntos=D("10"), canon=D("1500000"), ipc=D("5.2"))
    assert r is not None and r.canon_nuevo == D("1578000.00")


def test_vivienda_con_regla_menor_al_ipc_respeta_lo_pactado() -> None:
    r = calcular(uso="vivienda", regla="fijo_pct", puntos=D("3"), canon=D("1500000"), ipc=D("5.2"))
    assert r is not None and r.canon_nuevo == D("1545000.00") and r.tope == D("1578000.00")


@pytest.mark.parametrize("canon", [D("1234567.89"), D("999999.99"), D("1.01"), D("2750000")])
@pytest.mark.parametrize("ipc", [D("0.01"), D("5.234"), D("9.999"), D("13.12")])
def test_el_canon_nuevo_nunca_supera_el_tope_aunque_haya_decimales(canon: D, ipc: D) -> None:
    r = calcular(uso="vivienda", regla="ipc_mas_puntos", puntos=D("20"), canon=canon, ipc=ipc)
    if r is not None:
        assert r.tope is not None and canon < r.canon_nuevo <= r.tope <= canon * (1 + ipc / 100)


def test_comercial_aplica_la_regla_pactada_sin_tope() -> None:
    r = calcular(uso="comercial", regla="fijo_pct", puntos=D("10"), canon=D("1500000"), ipc=D("5.2"))
    assert r is not None and r.canon_nuevo == D("1650000.00") and r.tope is None
    # Sin IPC cargado, una regla fija igual se propone: el IPC no interviene.
    assert calcular(uso="comercial", regla="fijo_pct", puntos=D("10"), canon=D("1500000"), ipc=None) is not None
    r = calcular(uso="comercial", regla="ipc_mas_puntos", puntos=D("2"), canon=D("1000000"), ipc=D("5"))
    assert r is not None and r.canon_nuevo == D("1070000.00")


def test_sin_ipc_no_hay_propuesta_donde_lo_necesita() -> None:
    assert calcular(uso="vivienda", regla="ipc", puntos=D(0), canon=D("1500000"), ipc=None) is None
    # Vivienda con regla fija también necesita el IPC: sin él no se puede verificar el tope.
    assert calcular(uso="vivienda", regla="fijo_pct", puntos=D(3), canon=D("1500000"), ipc=None) is None
    assert calcular(uso="comercial", regla="ipc", puntos=D(0), canon=D("1500000"), ipc=None) is None


def test_regla_ninguno_y_resultados_que_no_suben_no_proponen() -> None:
    assert calcular(uso="comercial", regla="ninguno", puntos=D(0), canon=D("1500000"), ipc=D(5)) is None
    assert calcular(uso="vivienda", regla="ipc", puntos=D(0), canon=D("1500000"), ipc=D(0)) is None


def test_ipc_del_anio_lee_la_configuracion_y_descarta_lo_invalido() -> None:
    config = InmobiliarioConfig.model_construct(ipc_por_anio={"2025": 5.2, "2024": -1.0})  # sin validar: dato viejo
    assert ajustes.ipc_del_anio(config, 2025) == D("5.2")
    assert ajustes.ipc_del_anio(config, 2024) is None  # un IPC negativo no es un dato cargado
    assert ajustes.ipc_del_anio(config, 2023) is None


# ------------------------------------------------------------------------------------------------ fechas
def test_sumar_meses_recorta_al_ultimo_dia() -> None:
    assert sumar_meses(date(2024, 2, 29), 12) == date(2025, 2, 28)
    assert sumar_meses(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert sumar_meses(date(2026, 11, 15), 3) == date(2027, 2, 15)


def test_siguiente_dia_de_pago() -> None:
    assert siguiente_dia_de_pago(date(2026, 12, 12), 15) == date(2026, 12, 15)
    assert siguiente_dia_de_pago(date(2026, 12, 15), 15) == date(2026, 12, 15)
    assert siguiente_dia_de_pago(date(2026, 12, 16), 15) == date(2027, 1, 15)
    assert siguiente_dia_de_pago(date(2027, 2, 10), 31) == date(2027, 2, 28)  # mes corto
    assert siguiente_dia_de_pago(date(2026, 12, 20), 31) == date(2026, 12, 31)


# ------------------------------------------------------------------------------------------------ avisos declarados
def test_los_avisos_declarados_son_validos_con_la_config_real() -> None:
    from pack_inmobiliario.module import InmobiliarioModule

    from core.gateway.aviso_registry import AvisoRegistry

    registro = AvisoRegistry()
    registro.registrar("pack_inmobiliario", InmobiliarioModule.declared_avisos, InmobiliarioConfig)
    eventos = {a.evento for a in InmobiliarioModule.declared_avisos}
    assert eventos == {
        "inmobiliario.contrato_en_mora",
        "inmobiliario.canon_ajuste_notificado",
        "inmobiliario.visita_encuesta",  # HU-INMO-21
        "inmobiliario.alerta_coincidencia",  # HU-INMO-22 (marketing)
        "inmobiliario.reenganche_lead",  # HU-INMO-22 (marketing)
        "inmobiliario.precio_bajo",  # HU-INMO-39 (marketing)
    }
    for evento in eventos:
        assert registro.get(evento) is not None


def test_el_aviso_de_mora_no_lleva_datos_del_arrendatario() -> None:
    from pack_inmobiliario.module import AvisoContratoEnMora

    assert set(AvisoContratoEnMora.model_fields) == {"customer_id", "contrato_id", "charge_id", "inmueble", "mora"}


# ------------------------------------------------------------------------------------------------ contrato estático
def _asignaciones(atributo: str, objetos: set[str]) -> list[tuple[str, int]]:
    ofensores: list[tuple[str, int]] = []
    for archivo in PACK.glob("*.py"):
        arbol = ast.parse(archivo.read_text(encoding="utf-8"))
        for nodo in ast.walk(arbol):
            if not isinstance(nodo, ast.Assign):
                continue
            for t in nodo.targets:
                if (
                    isinstance(t, ast.Attribute)
                    and t.attr == atributo
                    and isinstance(t.value, ast.Name)
                    and t.value.id in objetos
                ):
                    ofensores.append((archivo.name, nodo.lineno))
    return ofensores


def test_solo_ajustes_py_asigna_el_estado_del_ajuste_y_el_canon_del_contrato() -> None:
    # `a` es el ajuste y `c` el contrato en `ajustes.py`; en `contratos.py` el canon del borrador sí se asigna (`c.canon`).
    assert {f for f, _ in _asignaciones("estado", {"a", "ajuste"})} <= {"ajustes.py"}
    assert {f for f, _ in _asignaciones("canon", {"c", "contrato"})} <= {"ajustes.py", "contratos.py"}


def test_el_cron_de_ajustes_no_asigna_el_estado_de_un_contrato() -> None:
    assert not [x for x in _asignaciones("estado", {"c", "contrato"}) if x[0] == "ajustes.py"]


def test_migracion_0012_cumple_las_reglas_de_aislamiento() -> None:
    texto = MIGRACION.read_text(encoding="utf-8")
    assert "FORCE ROW LEVEL SECURITY" in texto
    assert "nullif(current_setting('app.tenant_id', true), '')::uuid" in texto
    codigo = re.sub(r"#.*", "", texto.split('"""', 2)[2])
    assert "GRANT SELECT, INSERT, UPDATE" in codigo and "DELETE" not in codigo.replace("NO DELETE", "")
    assert 'down_revision = "pack_inmobiliario_0011"' in texto
    assert "pack_subscriptions" not in codigo
    assert "uq_pack_inmobiliario_ajustes_canon_aniversario" in texto
    assert "estado <> 'descartado'" in texto
    assert "canon_nuevo <= tope_calculado" in texto


def test_los_estados_de_la_migracion_son_los_del_modelo() -> None:
    from pack_inmobiliario import models

    texto = MIGRACION.read_text(encoding="utf-8")
    for nombre, valores in (
        ("USOS", models.USOS_CONTRATO),
        ("REGLAS_INCREMENTO", models.REGLAS_INCREMENTO),
        ("ESTADOS_AJUSTE", models.ESTADOS_AJUSTE),
    ):
        encontrado = re.search(rf"^{nombre} = \(([^)]*)\)", texto, re.M)
        assert encontrado is not None
        assert tuple(re.findall(r'"(\w+)"', encontrado.group(1))) == valores


def test_el_pack_no_programa_el_valor_sin_ser_el_dueno() -> None:
    texto = (PACK / "ajustes.py").read_text(encoding="utf-8")
    assert "solicitante=PLUGIN_ID" in texto and "pack_subscriptions" not in texto.replace("pack-subscriptions", "")
