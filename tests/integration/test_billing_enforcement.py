"""Enforcement de cuotas y estado operacional por billing (ADR-0045).

Genéricos: crean tenants desechables y, cuando hace falta, bajan el límite del
plan escribiendo directo en la suscripción (no se tocan datos de cliente real).
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


def _uniq(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:6]}"


async def _onboard(slug: str) -> uuid.UUID:
    from _habilidades import onboard_tenant

    tid, _ = await onboard_tenant(
        name=f"Tenant enforce {slug}",
        slug=slug,
        business_description="Enforcement de cuotas (test genérico).",
    )
    return tid


async def _set_subscription(tenant_id: uuid.UUID, **fields) -> None:
    """Actualiza la suscripción del tenant (RLS-scoped)."""
    from core.db.models import TenantSubscription
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id):
        async with get_session() as session:
            sub = (
                await session.execute(
                    select(TenantSubscription).where(
                        TenantSubscription.tenant_id == tenant_id,
                        TenantSubscription.deleted_at.is_(None),
                    )
                )
            ).scalar_one()
            for key, value in fields.items():
                setattr(sub, key, value)
            await session.commit()


async def test_tenant_con_trial_vigente_es_operacional():
    from core.billing.enforcement import is_tenant_operational

    tid = await _onboard(_uniq("enf-vigente"))
    assert await is_tenant_operational(tid) is True


async def test_trial_vencido_no_operacional():
    from core.billing.enforcement import is_tenant_operational

    tid = await _onboard(_uniq("enf-vencido"))
    past = datetime.now(UTC) - timedelta(days=1)
    await _set_subscription(tid, status="trialing", trial_ends_at=past, period_end=past)
    assert await is_tenant_operational(tid) is False


async def test_estado_bloqueante_no_operacional():
    from core.billing.enforcement import is_tenant_operational

    tid = await _onboard(_uniq("enf-status"))
    await _set_subscription(tid, status="past_due")
    assert await is_tenant_operational(tid) is False


async def test_sin_suscripcion_grandfathered():
    """Un tenant sin suscripción se considera operacional (no se corta por datos legados)."""
    from core.billing.enforcement import is_tenant_operational
    from core.db.models import TenantSubscription
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _onboard(_uniq("enf-sin"))
    async with tenant_scope(tid):
        async with get_session() as session:
            sub = (
                await session.execute(
                    select(TenantSubscription).where(TenantSubscription.tenant_id == tid)
                )
            ).scalar_one()
            await session.delete(sub)
            await session.commit()
    assert await is_tenant_operational(tid) is True


async def test_quota_decision_ilimitado_no_bloquea():
    from core.billing.enforcement import check_metric
    from core.billing.plans import PLANS_BY_ID

    tid = await _onboard(_uniq("enf-ilim"))
    original = PLANS_BY_ID["free"]
    from core.billing.plans import Plan

    unlimited = Plan(
        id="free", name="Free", price_cop=0, trial_days=30,
        limits={**original.limits, "clientes": None},
    )
    PLANS_BY_ID["free"] = unlimited
    try:
        assert await check_metric(tid, "clientes") is True
    finally:
        PLANS_BY_ID["free"] = original



# ------------------------------------------------------- negocio exento y alerta al bloquear (enmienda ADR-0045)
async def _conexion_activa(tenant_id: uuid.UUID) -> None:
    from core.db.models import ChannelConnection
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id):
        async with get_session() as session:
            session.add(
                ChannelConnection(
                    tenant_id=tenant_id,
                    channel="telegram",
                    provider="telegram",
                    type_id="telegram",
                    category="communication",
                    label="Telegram",
                    active=True,
                    is_primary=False,
                    external_id=_uniq("tg"),
                )
            )
            await session.commit()


async def _status(tenant_id: uuid.UUID) -> str:
    from core.billing.service import get_active_subscription

    return (await get_active_subscription(tenant_id)).status


@pytest.fixture
def bloqueos(monkeypatch: pytest.MonkeyPatch) -> list:
    """Captura los negocios que el cron anota para alertar (sin mandar nada)."""
    from core.tasks import billing_lifecycle

    anotados: list = []

    async def capturar(bloqueado) -> None:
        anotados.append(bloqueado)

    monkeypatch.setattr(billing_lifecycle, "_alertar_bloqueo", capturar)
    return anotados


async def test_negocio_exento_no_pasa_a_past_due_ni_se_bloquea(monkeypatch, bloqueos):
    from core.billing.enforcement import is_tenant_operational
    from core.config import get_settings
    from core.tasks.billing_lifecycle import normalize_expired_subscriptions

    tid = await _onboard(_uniq("enf-casa"))
    await _conexion_activa(tid)
    await _set_subscription(
        tid, plan_id="premium", status="active", trial_ends_at=None, period_end=datetime.now(UTC) - timedelta(days=3)
    )
    monkeypatch.setenv("BILLING_NEGOCIOS_EXENTOS", str(tid))
    get_settings.cache_clear()
    try:
        await normalize_expired_subscriptions()
        assert await _status(tid) == "active"
        assert await is_tenant_operational(tid) is True
        assert not [b for b in bloqueos if b.tenant_id == tid]
    finally:
        monkeypatch.delenv("BILLING_NEGOCIOS_EXENTOS", raising=False)
        get_settings.cache_clear()
    assert await is_tenant_operational(tid) is False  # sin la exención, el bloqueo duro de siempre


async def test_negocio_con_conexiones_que_pasa_a_past_due_se_alerta(bloqueos):
    from core.tasks.billing_lifecycle import normalize_expired_subscriptions

    slug = _uniq("enf-alerta")
    tid = await _onboard(slug)
    await _conexion_activa(tid)
    await _set_subscription(
        tid, plan_id="premium", status="active", trial_ends_at=None, period_end=datetime.now(UTC) - timedelta(days=1)
    )
    await normalize_expired_subscriptions()
    assert await _status(tid) == "past_due"
    [bloqueado] = [b for b in bloqueos if b.tenant_id == tid]
    assert (bloqueado.slug, bloqueado.estado, bloqueado.conexiones) == (slug, "past_due", 1)

    await normalize_expired_subscriptions()  # ya estaba en past_due: no vuelve a alertar
    assert len([b for b in bloqueos if b.tenant_id == tid]) == 1


async def test_negocio_sin_conexiones_que_vence_no_se_alerta(bloqueos):
    from core.tasks.billing_lifecycle import normalize_expired_subscriptions

    tid = await _onboard(_uniq("enf-sin-con"))
    past = datetime.now(UTC) - timedelta(days=1)
    await _set_subscription(tid, status="trialing", trial_ends_at=past, period_end=past)
    await normalize_expired_subscriptions()
    assert await _status(tid) == "expired"
    assert not [b for b in bloqueos if b.tenant_id == tid]
