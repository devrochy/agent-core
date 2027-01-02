"""Anomalías de servidor del ciclo de pruebas del 2027-01-01 que no necesitan base de datos."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError


def test_el_proveedor_de_demostracion_no_tiene_costo() -> None:
    """A-20: al proveedor falso le faltaba `estimate_cost_usd` y el chat de prueba daba 500."""
    from core.llm.base import costo_de_respuesta
    from core.llm.fake_provider import FakeProvider
    from core.llm.types import LLMUsageInfo

    assert costo_de_respuesta(FakeProvider(), LLMUsageInfo(input_tokens=10, output_tokens=5)) == 0


def test_un_campo_mal_escrito_no_crea_el_negocio() -> None:
    """A-14: `admin_mail` se ignoraba y el negocio nacía sin dueño."""
    from core.api.routers.platform import TenantCreate

    with pytest.raises(ValidationError, match="admin_mail"):
        TenantCreate.model_validate({"name": "Negocio", "admin_mail": "a@b.co"})
    # Un panel viejo todavía puede mandar `packs`: se acepta y no hace nada (ADR-0206).
    assert TenantCreate.model_validate({"name": "Negocio", "packs": ["pack_commerce"]}).name == "Negocio"


def test_primeros_pasos_cuenta_solo_lo_que_nombra() -> None:
    """A-65: «25 productos» con 11 cargados: sumaba citas y clientes de cartera."""
    from core.primeros_pasos.contrato import ContenidoCargado
    from core.primeros_pasos.reglas import paso_catalogo

    antes = datetime(2026, 12, 1, tzinfo=UTC)
    paso = paso_catalogo(
        [
            ("pack_calendar", ContenidoCargado(tipo="servicios", cantidad=8, primero_en=antes, seccion="a")),
            ("pack_commerce", ContenidoCargado(tipo="catalogo", cantidad=11, primero_en=antes, seccion="b")),
        ]
    )
    assert (paso.tipo, paso.cantidad) == ("catalogo", 11)


def test_las_areas_del_reporte_no_muestran_codigos_ni_se_repiten(monkeypatch: pytest.MonkeyPatch) -> None:
    """A-12: «Pack inmobiliario · Kpis», «Pack personal», «Costos LLM» y «Suscripciones» dos veces."""
    from core.feedback import catalogo
    from core.plugin_manager import plugin_manager

    if not plugin_manager.list_modules():
        plugin_manager.scan()
    monkeypatch.setattr(plugin_manager, "active_ids", lambda: [m.id for m in plugin_manager.list_modules()])
    areas = catalogo.areas()
    assert len(set(areas.values())) == len(areas)
    assert not [e for e in areas.values() if "pack_" in e or "pack " in e.lower() or "LLM" in e]
    assert areas["pack_inmobiliario:kpis"] == "Inmobiliaria · KPIs"
    assert list(areas.values()).count("Suscripciones") == 1
    assert list(areas)[-1] == catalogo.AREA_OTRA
    # Lo que ya no se ofrece por repetido se sigue aceptando: un cliente viejo puede mandarlo.
    assert "pack_subscriptions:suscripciones" in areas and "pack_subscriptions" in catalogo.claves_de_area()
    assert set(areas) <= catalogo.claves_de_area()


def test_las_columnas_del_csv_con_el_mismo_nombre_se_juntan() -> None:
    """A-71: «Interés» lo aportan dos habilidades; sale una columna con los dos valores."""
    from core.api.routers.leads import _agrupar_por_nombre, _valor_agrupado
    from core.shared.lead_registry import LeadColumn

    grupos = _agrupar_por_nombre(
        [LeadColumn(key="interes", label="Interés"), LeadColumn(key="inmo_interes", label="Interés")]
    )
    assert grupos == {"Interés": ["interes", "inmo_interes"]}
    assert _valor_agrupado({"interes": "Casa", "inmo_interes": "Arriendo"}, grupos["Interés"]) == "Casa · Arriendo"
    assert _valor_agrupado({"interes": "Casa", "inmo_interes": "Casa"}, grupos["Interés"]) == "Casa"
    assert _valor_agrupado({"inmo_interes": "Casa"}, grupos["Interés"]) == "Casa"


def test_ninguna_habilidad_muestra_codigos_de_decision_en_su_descripcion() -> None:
    """A-72: «(ADR-0083)» a la vista del dueño. La de la agenda la corrige otra rama."""
    from pack_subscriptions.module import SubscriptionsModule

    assert "ADR-" not in SubscriptionsModule.description
