"""Tope de tipos de pago por plan (ADR-0220, HU-PAG-01, ADR-0142/0208). Sin base de datos.

- `tipos_de_pago` es una métrica estructural: se cuenta en vivo y solo bloquea CRECER.
- Valores por plan: free 2, basic 4, premium 8, empresarial 20.
- El 409 es `plan_limit_tipos_de_pago` y habla de tipos de pago, no del mensaje genérico.
"""

from __future__ import annotations

import pytest


@pytest.mark.parametrize(
    ("plan_id", "tope"),
    [("free", 2), ("basic", 4), ("premium", 8), ("empresarial", 20)],
)
def test_tope_por_plan(plan_id: str, tope: int) -> None:
    from core.billing.plans import plan_limits

    assert plan_limits(plan_id)["tipos_de_pago"] == tope


def test_es_metrica_estructural_registrada() -> None:
    from core.billing.enforcement import GROWTH_METRICS
    from core.billing.metrics import METRIC_KEYS, metric_label

    assert "tipos_de_pago" in METRIC_KEYS
    assert "tipos_de_pago" in GROWTH_METRICS
    assert metric_label("tipos_de_pago") == "Tipos de pago"


def test_el_409_dice_que_son_tipos_de_pago() -> None:
    from core.api.plan_limits import plan_limit_error
    from core.billing.enforcement import QuotaExceeded

    error = plan_limit_error(QuotaExceeded("tipos_de_pago", 2, 2))
    assert error.status_code == 409
    assert error.code == "plan_limit_tipos_de_pago"
    assert "tipo(s) de pago" in error.message
    assert error.details == {"metric": "tipos_de_pago", "used": 2, "limit": 2}
