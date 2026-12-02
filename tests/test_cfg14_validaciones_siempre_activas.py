"""HU-CFG-14 (SPEC-37): los interruptores del verificador no los apaga el negocio.

El turno descarta `verificador_*` (y los nombres viejos que los alias traducen) de `disabled_guardrails`
aunque una fila antigua los traiga; los guardrails de pack sí se respetan. La lista de «apagables» del
negocio ya no los ofrece.
"""

from __future__ import annotations

from core.api.routers.settings import _available_guardrails
from core.orchestrator.verificador import TOGGLES, desactivados_del_negocio


def test_los_interruptores_del_verificador_nunca_quedan_apagados() -> None:
    guardado = [*TOGGLES, "crm_amount_check", "crm_completion_check", "cob_promesa_check"]
    assert desactivados_del_negocio(guardado) == {"cob_promesa_check"}


def test_sin_nada_apagado_no_hay_desactivados() -> None:
    assert desactivados_del_negocio(None) == set()
    assert desactivados_del_negocio([]) == set()


def test_basura_en_la_lista_no_rompe_el_turno() -> None:
    assert desactivados_del_negocio([None, 3, "", "cal_x"]) == {"cal_x"}


def test_los_apagables_del_negocio_no_incluyen_el_verificador() -> None:
    assert set(_available_guardrails({"pack_inexistente"})).isdisjoint(TOGGLES)
