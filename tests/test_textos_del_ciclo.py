"""Textos que ve el negocio: concordancia y sin códigos internos (A-72 y A-73)."""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from pack_calendar.module import GoogleCalendarModule
from pack_cobranza import avisos
from pack_commerce.config import CRMConfig
from pack_subscriptions.module import SubscriptionsModule


def _texto(tipo: str, n: int) -> str:
    aviso = avisos.Aviso(tipo=tipo, cartera_id=uuid4(), cuotas=n, clientes=n, valor=Decimal(1000), fecha=date(2027, 1, 2))
    return avisos.texto(aviso, dias=1)[1]


def test_el_aviso_de_mora_y_el_recordatorio_concuerdan() -> None:
    assert _texto(avisos.MORA, 1).startswith("1 cliente supera el umbral de mora, con 1 cuota atrasada (")
    assert _texto(avisos.MORA, 2).startswith("2 clientes superan el umbral de mora, con 2 cuotas atrasadas (")
    assert "1 cuota de 1 cliente vence mañana" in _texto(avisos.RECORDATORIO, 1)
    assert "2 cuotas de 2 clientes vencen mañana" in _texto(avisos.RECORDATORIO, 2)


@pytest.mark.parametrize("modulo", [GoogleCalendarModule, SubscriptionsModule])
def test_la_descripcion_de_la_habilidad_no_cita_un_adr(modulo) -> None:
    assert "ADR" not in modulo.description


def test_la_calificacion_de_leads_tiene_nombre_en_espanol() -> None:
    assert CRMConfig.model_json_schema()["properties"]["scoring_mode"]["title"] == "Calificación de leads"
