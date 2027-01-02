"""HU-TDA-10 · ADR-0235 · El plan decide si la tienda lleva el pie de la plataforma, contra la BD real."""

from __future__ import annotations

import os

import pytest
from test_hu_tda_02_catalogo_publico import (  # noqa: F401
    URL,
    _entorno,
    _negocio,
    _packs_registrados,
    _sql,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


async def test_el_plan_decide_el_pie_y_una_falla_lo_deja(app_client, monkeypatch) -> None:
    from core.billing import features_del_plan

    tid, slug = await _negocio()
    _, otro = await _negocio()  # sigue en Premium

    async def marca_propia(host: str = slug) -> bool:
        r = await app_client.get(f"{URL}/resolver", params={"host": host})
        assert r.status_code == 200, r.text
        return r.json()["marca_propia"]

    for plan, esperada in (("premium", True), ("basic", False), ("empresarial", True)):
        assert await _sql(tid, "update tenant_subscriptions set plan_id = :p where tenant_id = :t", p=plan) == 1
        assert await marca_propia() is esperada, plan
        assert await marca_propia(otro) is True

    async def rota(*_a, **_k):
        raise RuntimeError("sin base")

    monkeypatch.setattr(features_del_plan, "marca_propia_del_negocio", rota)
    assert await marca_propia() is False
