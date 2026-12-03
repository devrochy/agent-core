"""Piezas puras del nacimiento y la calificación de un referido (HU-REF-07, ADR-0214 §5 y §8). Lo que necesita la
base de datos está en `tests/integration/test_referidos_calificacion.py`."""

from __future__ import annotations

import uuid

import pytest

from core.referrals.consumidores import (
    MOTIVO_PUBLICO,
    REGLA_MISMA_PERSONA,
    REGLA_MISMO_CORREO,
    REGLA_MISMO_DUENO,
    SenalesDelAlta,
    decidir_antiabuso,
    normalizar_codigo,
    recompensa_del_plan,
)
from core.referrals.programa import DEFECTOS


@pytest.mark.parametrize("valor", ["abcd2345", " ABCD 2345 ", "abcd-2345", "ABCD_2345\n"])
def test_ref07_un_codigo_se_normaliza_a_mayusculas_sin_espacios_ni_guiones(valor: str) -> None:
    assert normalizar_codigo(valor) == "ABCD2345"


@pytest.mark.parametrize("valor", ["", None, "ABCD234", "ABCD23456", "ABCD234O", "ABCD2341", "ABCDI345", "ABCDL345", "ABCD234!"])
def test_ref07_lo_que_no_tiene_la_forma_de_un_codigo_no_es_un_codigo(valor: str | None) -> None:
    assert normalizar_codigo(valor) is None


def test_ref07_el_antiabuso_sin_coincidencias_deja_pasar() -> None:
    a = SenalesDelAlta(admin_ids=frozenset({uuid.uuid4()}), correos=frozenset({"c:1"}), huellas=frozenset({"tel:1"}))
    b = SenalesDelAlta(admin_ids=frozenset({uuid.uuid4()}), correos=frozenset({"c:2"}), huellas=frozenset({"tel:2"}))
    assert decidir_antiabuso(a, b) is None
    assert decidir_antiabuso(SenalesDelAlta(), SenalesDelAlta()) is None


def test_ref07_cada_regla_del_antiabuso_salta_sola_y_en_el_orden_del_adr() -> None:
    cuenta = uuid.uuid4()
    assert decidir_antiabuso(SenalesDelAlta(admin_ids=frozenset({cuenta})), SenalesDelAlta(admin_ids=frozenset({cuenta}))) == REGLA_MISMO_DUENO
    assert decidir_antiabuso(SenalesDelAlta(correos=frozenset({"x"})), SenalesDelAlta(correos=frozenset({"x"}))) == REGLA_MISMO_CORREO
    assert decidir_antiabuso(SenalesDelAlta(huellas=frozenset({"doc:9"})), SenalesDelAlta(huellas=frozenset({"doc:9"}))) == REGLA_MISMA_PERSONA
    todo = SenalesDelAlta(admin_ids=frozenset({cuenta}), correos=frozenset({"x"}), huellas=frozenset({"tel:1"}))
    assert decidir_antiabuso(todo, todo) == REGLA_MISMO_DUENO


def test_ref07_el_motivo_publico_es_generico_y_no_nombra_ninguna_senal() -> None:
    for palabra in ("dueño", "dueno", "correo", "teléfono", "telefono", "documento", "persona", "cuenta"):
        assert palabra not in MOTIVO_PUBLICO.lower()


def test_ref07_la_recompensa_sale_del_plan_y_free_no_tiene() -> None:
    assert recompensa_del_plan(DEFECTOS, "basic") == (3_000, 1_500)
    assert recompensa_del_plan(DEFECTOS, "empresarial") == (18_000, 6_000)
    assert recompensa_del_plan(DEFECTOS, "free") is None
    assert recompensa_del_plan(DEFECTOS, "desconocido") is None
    assert recompensa_del_plan({"recompensas": {"basic": {"referidor": 0, "referido": 5}}}, "basic") is None
    assert recompensa_del_plan({"recompensas": {"basic": {"referidor": True, "referido": 5}}}, "basic") is None
