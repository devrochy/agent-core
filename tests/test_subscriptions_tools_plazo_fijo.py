"""HU-INMO-08 / ADR-0160 §4: las tools `sub_*` no actúan sobre un contrato sin autogestión y, con varias candidatas,
piden cuál en vez de tomar la más reciente."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

import core.subscriptions.tools as tools_mod
from core.subscriptions import SubscriptionError

PLAN = {"subscription_id": "00000000-0000-0000-0000-00000000000a", "numero_publico": "SUB-0001", "plan": "Pro", "estado": "activa", "autogestion": True}
CONTRATO = {
    "subscription_id": "00000000-0000-0000-0000-00000000000c", "numero_publico": "SUB-0002", "plan": "Arriendo", "estado": "activa", "autogestion": False,
}


class _Cap:
    provider_id = "pack_subscriptions"

    def __init__(self, vistas):
        self.vistas = vistas
        self.llamadas: list[str] = []

    async def list_for_customer(self, customer_id):
        return self.vistas

    async def pause(self, subscription_id, *, reason="", actor=""):
        self.llamadas.append(f"pause:{subscription_id}")
        return {"estado": "pausada"}

    async def cancel(self, subscription_id, *, reason="", actor=""):
        self.llamadas.append(f"cancel:{subscription_id}")
        return {"estado": "cancelada"}

    async def charge_link(self, subscription_id, *, period=""):
        self.llamadas.append(f"link:{subscription_id}")
        return {"url": "", "referencia": "r", "periodo": "2027-01", "monto": 1.0}


def _usar(monkeypatch, vistas) -> _Cap:
    cap = _Cap(vistas)

    async def _del_negocio(tenant_id):
        return cap

    monkeypatch.setattr(tools_mod, "capability_del_negocio", _del_negocio)
    monkeypatch.setattr(tools_mod, "get_current_tenant_id", lambda: uuid.uuid4())
    return cap


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), idempotency_key="k", channel="t")


@pytest.mark.asyncio
async def test_pausar_excluye_el_contrato_y_actua_sobre_el_plan(monkeypatch) -> None:
    cap = _usar(monkeypatch, [CONTRATO, PLAN])
    await tools_mod.SubscriptionSkill().pausar({}, _ctx())
    assert cap.llamadas == ["pause:00000000-0000-0000-0000-00000000000a"]


@pytest.mark.asyncio
@pytest.mark.parametrize("accion", ["pausar", "cancelar"])
async def test_solo_con_un_contrato_se_escala(monkeypatch, accion) -> None:
    cap = _usar(monkeypatch, [CONTRATO])
    with pytest.raises(SubscriptionError) as exc:
        await getattr(tools_mod.SubscriptionSkill(), accion)({}, _ctx())
    assert exc.value.code == "sin_autogestion" and exc.value.escalate
    assert cap.llamadas == []


@pytest.mark.asyncio
async def test_con_varias_candidatas_pide_cual_y_acepta_el_numero(monkeypatch) -> None:
    otro = {**PLAN, "subscription_id": "00000000-0000-0000-0000-00000000000b", "numero_publico": "SUB-0003"}
    cap = _usar(monkeypatch, [PLAN, otro])
    with pytest.raises(SubscriptionError) as exc:
        await tools_mod.SubscriptionSkill().cancelar({}, _ctx())
    assert exc.value.code == "varias_suscripciones"
    assert {o["numero_publico"] for o in exc.value.data["opciones"]} == {"SUB-0001", "SUB-0003"}
    await tools_mod.SubscriptionSkill().cancelar({"numero_publico": "SUB-0003"}, _ctx())
    assert cap.llamadas == ["cancel:00000000-0000-0000-0000-00000000000b"]
    # Un número que no es del cliente no encuentra nada: el dato del modelo se valida contra sus suscripciones.
    resultado = await tools_mod.SubscriptionSkill().cancelar({"numero_publico": "SUB-9999"}, _ctx())
    assert resultado["encontrado"] is False


@pytest.mark.asyncio
async def test_link_de_pago_si_incluye_el_contrato(monkeypatch) -> None:
    cap = _usar(monkeypatch, [CONTRATO])
    await tools_mod.SubscriptionSkill().link_pago({}, _ctx())
    assert cap.llamadas == ["link:00000000-0000-0000-0000-00000000000c"]


@pytest.mark.asyncio
async def test_consultar_lista_todas_cuando_hay_varias(monkeypatch) -> None:
    _usar(monkeypatch, [PLAN, CONTRATO])
    r = await tools_mod.SubscriptionSkill().consultar({}, _ctx())
    assert [s["numero_publico"] for s in r["suscripciones"]] == ["SUB-0001", "SUB-0002"]
