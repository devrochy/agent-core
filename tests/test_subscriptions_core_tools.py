"""HU-SUB-01 / ADR-0106: las tools `sub_*` viven en el core y despachan al
proveedor del negocio; se ofrecen solo con un proveedor habilitado."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

import core.subscriptions.tools as tools_mod
from core.subscriptions import subscription_registry

NOMBRES = {"sub_consultar", "sub_link_pago", "sub_pausar", "sub_cancelar", "sub_cambiar_plan"}
# Las del procedimiento `cambiar_plan` (HU-AOS-08): mismo predicado, pero no `always_available`.
NOMBRES |= {"sub_cotizar_cambio_plan", "sub_aplicar_cambio_plan"}
# SPEC-43 (HU-SUB-29): las de inscripción, también solo del procedimiento `contratar_plan`.
NOMBRES |= {"sub_listar_planes", "sub_cotizar_inscripcion", "sub_confirmar_inscripcion", "sub_inscribir"}
# ADR-0219: verificar el correo por código antes de inscribir (solo del procedimiento, en un vendedor).
NOMBRES |= {"sub_verificar_correo"}


class _FakeCap:
    provider_id = "pack_subscriptions"

    def __init__(self) -> None:
        self.subscription_id = str(uuid.uuid4())

    async def list_for_customer(self, customer_id):
        return [
            {"subscription_id": self.subscription_id, "plan": "Basic", "estado": "activa"}
        ]

    async def charge_link(self, subscription_id, *, period=""):
        return {"url": "https://x", "referencia": "ref-1", "periodo": "2026-10", "monto": 100.0}

    async def pause(self, subscription_id, *, reason="", actor=""):
        return {"subscription_id": str(subscription_id), "estado": "pausada"}

    async def cancel(self, subscription_id, *, reason="", actor=""):
        return {"subscription_id": str(subscription_id), "estado": "cancelada"}

    async def change_plan(self, subscription_id, *, plan_id, plan, **_kw):
        return {"subscription_id": str(subscription_id), "estado": "activa", "plan": plan["nombre"]}

    async def plan_por_codigo(self, codigo):
        if codigo != "PLAN-PREMIUM":
            return None
        return {"plan_code": "PLAN-PREMIUM", "plan_id": "plan-premium", "nombre": "Premium", "precio": 600000.0,
                "moneda": "COP", "periodicidad": "mensual", "trial_dias": 0}


@pytest.fixture()
def fake_cap(monkeypatch):
    cap = _FakeCap()
    subscription_registry.register("pack_subscriptions", cap)
    async def _cap_del_negocio(tenant_id):
        return cap
    monkeypatch.setattr(tools_mod, "capability_del_negocio", _cap_del_negocio)
    monkeypatch.setattr(tools_mod, "get_current_tenant_id", lambda: uuid.uuid4())
    yield cap
    subscription_registry.unregister("pack_subscriptions")


def _ctx(customer_id: uuid.UUID | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        conversation_id=uuid.uuid4(),
        customer_id=customer_id or uuid.uuid4(),
        idempotency_key=str(uuid.uuid4()),
        channel="test",
    )


def test_las_tools_estan_en_el_core() -> None:
    skill = tools_mod.SubscriptionSkill()
    herramientas = {t.name for t in skill.get_tools()}
    assert herramientas == NOMBRES


@pytest.mark.asyncio
async def test_predicado_solo_con_proveedor_habilitado(monkeypatch, fake_cap) -> None:
    import core.agents.instalaciones_agente as inst_mod

    async def _packs_con(packs: set[str]) -> set[str]:
        return packs

    skill = tools_mod.SubscriptionSkill()
    herramientas = skill.get_tools()
    assert all(t.connection_predicate is not None for t in herramientas)

    monkeypatch.setattr(inst_mod, "packs_del_negocio", lambda: _packs_con({"pack_subscriptions"}))

    pred = herramientas[0].connection_predicate
    assert pred is not None and await pred(set()) is True

    monkeypatch.setattr(inst_mod, "packs_del_negocio", lambda: _packs_con(set()))
    assert await pred(set()) is False


@pytest.mark.asyncio
async def test_sub_consultar_despacha_y_envuelve_la_vista(fake_cap) -> None:
    resultado = await tools_mod.SubscriptionSkill().consultar({}, _ctx())
    assert resultado == {
        "encontrado": True,
        "subscription_id": fake_cap.subscription_id,
        "plan": "Basic",
        "estado": "activa",
        "estado_para_el_cliente": "activa",
    }


@pytest.mark.asyncio
async def test_sub_link_pago_despacha(fake_cap) -> None:
    resultado = await tools_mod.SubscriptionSkill().link_pago({}, _ctx())
    assert resultado["url"] == "https://x"
    assert resultado["referencia"] == "ref-1"
    # El core adjunta el link exacto aunque el modelo no lo copie (journeys HU-SUB-12).
    assert "https://x" in resultado["_safe_append"]
    assert "2026-10" in resultado["_safe_append"]


@pytest.mark.asyncio
async def test_sub_pausar_y_cancelar_despachan(fake_cap) -> None:
    skill = tools_mod.SubscriptionSkill()
    assert (await skill.pausar({}, _ctx()))["estado"] == "pausada"
    assert (await skill.cancelar({}, _ctx()))["estado"] == "cancelada"


@pytest.mark.asyncio
async def test_sub_cambiar_plan_usa_el_precio_del_catalogo(fake_cap) -> None:
    """HU-SUB-07 (ADR-0111): el precio que mande el LLM se ignora; manda el catálogo."""
    recibido = {}

    async def _change_plan(subscription_id, *, plan_id, plan, **_kw):
        recibido.update(plan_id=plan_id, plan=plan)
        return {"subscription_id": str(subscription_id), "estado": "activa", "plan": "Basic",
                "cambio": "pendiente_pago",
                "cargo_cambio": {"monto": 200000.0, "link": "https://pagos/x", "referencia": "sub-1"}}

    fake_cap.change_plan = _change_plan
    resultado = await tools_mod.SubscriptionSkill().cambiar_plan(
        {"plan_code": "PLAN-PREMIUM", "precio": 0, "nombre": "Gratis"}, _ctx()
    )
    assert recibido["plan_id"] == "plan-premium"
    assert recibido["plan"]["precio"] == 600000.0
    assert "https://pagos/x" in resultado["_safe_append"]


@pytest.mark.asyncio
async def test_sub_cambiar_plan_a_un_plan_que_no_existe(fake_cap) -> None:
    from core.subscriptions import SubscriptionError

    with pytest.raises(SubscriptionError) as exc:
        await tools_mod.SubscriptionSkill().cambiar_plan({"plan_code": "PLAN-INVENTADO"}, _ctx())
    assert exc.value.code == "plan_no_encontrado"


@pytest.mark.asyncio
async def test_sub_cambiar_plan_sin_datos_es_error_controlado(fake_cap) -> None:
    from core.subscriptions import SubscriptionError

    with pytest.raises(SubscriptionError) as exc:
        await tools_mod.SubscriptionSkill().cambiar_plan(
            {"plan_code": ""}, _ctx()
        )
    assert exc.value.code == "plan_invalido"


@pytest.mark.asyncio
async def test_sin_proveedor_es_error_controlado(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from core.subscriptions import SubscriptionError

    monkeypatch.setattr(tools_mod, "capability_del_negocio", AsyncMock(return_value=None))
    monkeypatch.setattr(tools_mod, "get_current_tenant_id", lambda: uuid.uuid4())
    with pytest.raises(SubscriptionError) as exc:
        await tools_mod.SubscriptionSkill().consultar({}, _ctx())
    assert exc.value.code == "sin_proveedor"
