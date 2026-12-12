"""HU-INMO-39 (rápido, sin base de datos): baja neta, umbral, aviso de marketing declarado y su texto."""

from __future__ import annotations

import string
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pack_inmobiliario import precio
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.module import AVISOS, InmobiliarioModule

from core.gateway.aviso_registry import CATEGORIA_MARKETING, validar

D = Decimal
T0 = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def _cambio(campo: str, antes: str, despues: str, minutos: int = 0) -> precio.Cambio:
    return precio.Cambio(uuid.uuid4(), campo, D(antes), D(despues), T0 + timedelta(minutes=minutos))


@pytest.mark.parametrize(
    ("antes", "despues", "pct"),
    [("2000000", "1900000", 5.0), ("2000000", "1800000", 10.0), ("2000000", "2100000", -5.0), ("2000000", "2000000", 0.0)],
)
def test_baja_neta_en_porcentaje(antes: str, despues: str, pct: float) -> None:
    assert precio.baja_neta_pct(D(antes), D(despues)) == pytest.approx(pct)


@pytest.mark.parametrize(("antes", "despues"), [(None, D(1)), (D(1), None), (D(0), D(0)), (D(-5), D(1))])
def test_sin_valores_comparables_no_hay_baja(antes: D | None, despues: D | None) -> None:
    assert precio.baja_neta_pct(antes, despues) == 0.0 and not precio.debe_avisar(antes, despues, 5.0)


def test_el_umbral_incluye_su_borde() -> None:
    assert precio.debe_avisar(D("2000000"), D("1900000"), 5.0)  # exactamente 5 %
    assert not precio.debe_avisar(D("2000000"), D("1900001"), 5.0)


def test_dos_bajas_se_suman_y_una_correccion_se_anula() -> None:
    dos_bajas = precio.neto_por_campo([_cambio("canon_mensual", "2000000", "1900000"), _cambio("canon_mensual", "1900000", "1700000", 5)])
    anterior, nuevo, ultimo = dos_bajas["canon_mensual"]
    assert (anterior, nuevo) == (D("2000000"), D("1700000")) and precio.debe_avisar(anterior, nuevo, 5.0)
    assert ultimo.creado == T0 + timedelta(minutes=5)
    correccion = precio.neto_por_campo([_cambio("canon_mensual", "2000000", "1000000"), _cambio("canon_mensual", "1000000", "2000000", 5)])
    assert not precio.debe_avisar(correccion["canon_mensual"][0], correccion["canon_mensual"][1], 5.0)


def test_los_campos_se_evaluan_por_separado() -> None:
    neto = precio.neto_por_campo([_cambio("canon_mensual", "2000000", "1000000"), _cambio("precio_venta", "300000000", "310000000", 1)])
    assert precio.debe_avisar(*neto["canon_mensual"][:2], 5.0)
    assert not precio.debe_avisar(*neto["precio_venta"][:2], 5.0)


def test_el_aviso_de_baja_es_de_marketing_con_tope_y_valida() -> None:
    (aviso,) = [a for a in AVISOS if a.evento == precio.EVENTO]
    assert aviso.categoria == CATEGORIA_MARKETING and aviso.tope_semanal == "alertas_max_por_semana"
    validar("pack_inmobiliario", aviso, InmobiliarioModule.config_schema)


def test_el_texto_solo_usa_variables_declaradas_y_trae_la_baja() -> None:
    (aviso,) = [a for a in AVISOS if a.evento == precio.EVENTO]
    config = InmobiliarioConfig()
    usadas = {n for _, n, _, _ in string.Formatter().parse(config.texto_precio_bajo) if n}
    assert usadas and usadas <= set(aviso.variables)
    assert "BAJA" in config.texto_precio_bajo
    extra = InmobiliarioConfig.model_fields["texto_precio_bajo"].json_schema_extra
    assert isinstance(extra, dict) and extra["mensaje"] == "whatsapp"


def test_umbral_y_reposo_por_defecto() -> None:
    config = InmobiliarioConfig()
    assert config.umbral_baja_precio_pct == 5.0 and config.espera_baja_precio_min == 60
    assert precio.PLANTILLA_META == "precio_bajo_para_ti"
