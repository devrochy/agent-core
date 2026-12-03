"""Comprobación activa de cobros pendientes: aplica lo aprobado en la pasarela y anula los enlaces caducados."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

_CENTAVOS_BASIC = 12_900_000


class _Pasarela:
    """Proveedor falso: `por_link` es lo que Wompi devuelve; `falla` simula que no responde."""

    provider_name = "wompi"

    def __init__(self, por_link=None, falla=False):
        self.por_link = por_link or {}
        self.falla = falla
        self.creados: list[str] = []

    async def create_payment_link(self, *, reference, amount_cop, expires_in_hours=24, plan_name=""):
        from core.billing.providers.base import PaymentLink

        self.creados.append(reference)
        return PaymentLink(provider_reference=f"link-{reference}", url=f"https://checkout.test/{reference}")

    async def transacciones_de_links(self, links, *, desde, hasta):
        from core.billing.providers.base import BillingProviderError

        if self.falla:
            raise BillingProviderError("sin respuesta")
        return {k: v for k, v in self.por_link.items() if k in links}


async def _tenant() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = f"cmp-{uuid.uuid4().hex[:6]}"
    tid, _ = await onboard_tenant(name=f"Comprobación {slug}", slug=slug, business_description="Test genérico.")
    return tid


async def _pago(tid, ref_link, *, horas=1):
    from core.db.models import SubscriptionPayment
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            p = (
                await session.execute(select(SubscriptionPayment).where(SubscriptionPayment.tenant_id == tid))
            ).scalar_one()
            p.provider_reference = ref_link
            p.updated_at = datetime.now(UTC) - timedelta(hours=horas)
            await session.commit()
            return p.id


async def _estado(tid) -> str:
    from core.db.models import SubscriptionPayment
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            return (
                await session.execute(select(SubscriptionPayment.status).where(SubscriptionPayment.tenant_id == tid))
            ).scalar_one()


async def _preparar(monkeypatch, pasarela):
    from core.billing import checkout

    monkeypatch.setattr(checkout, "get_billing_provider", lambda: pasarela)
    monkeypatch.setattr("core.billing.comprobacion.get_billing_provider", lambda: pasarela)
    tid = await _tenant()
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await checkout.start_subscription("basic")
    return tid


async def test_aprobado_en_la_pasarela_se_aplica(monkeypatch):
    from core.billing.comprobacion import comprobar_cobros_pendientes
    from core.billing.providers.base import TransaccionDeLink

    pasarela = _Pasarela()
    tid = await _preparar(monkeypatch, pasarela)
    await _pago(tid, "link-ok")
    pasarela.por_link = {"link-ok": [TransaccionDeLink("tx-ok", "aprobado", _CENTAVOS_BASIC)]}
    r = await comprobar_cobros_pendientes(tid)
    assert r["aplicados"] == 1
    assert await _estado(tid) == "aprobado"
    # Idempotente: una segunda corrida no vuelve a aplicar nada.
    assert (await comprobar_cobros_pendientes(tid))["pendientes"] == 0


async def test_monto_distinto_no_se_aplica(monkeypatch):
    from core.billing.comprobacion import comprobar_cobros_pendientes
    from core.billing.providers.base import TransaccionDeLink

    pasarela = _Pasarela()
    tid = await _preparar(monkeypatch, pasarela)
    await _pago(tid, "link-x")
    pasarela.por_link = {"link-x": [TransaccionDeLink("tx-x", "aprobado", 100)]}
    r = await comprobar_cobros_pendientes(tid)
    assert r["aplicados"] == 0 and await _estado(tid) == "pendiente"


async def test_enlace_caducado_se_anula_y_se_crea_otro(monkeypatch):
    from core.billing import checkout
    from core.billing.comprobacion import comprobar_cobros_pendientes
    from core.shared.tenant import tenant_scope

    pasarela = _Pasarela()
    tid = await _preparar(monkeypatch, pasarela)
    await _pago(tid, "link-viejo", horas=30)
    r = await comprobar_cobros_pendientes(tid)
    assert r["anulados"] == 1 and await _estado(tid) == "anulado"
    async with tenant_scope(tid):
        url = await checkout.start_subscription("basic")
    assert url and "link-viejo" not in url and len(pasarela.creados) == 2


async def test_enlace_reciente_sin_pago_se_conserva(monkeypatch):
    from core.billing.comprobacion import comprobar_cobros_pendientes

    tid = await _preparar(monkeypatch, _Pasarela())
    await _pago(tid, "link-nuevo", horas=2)
    r = await comprobar_cobros_pendientes(tid)
    assert r["anulados"] == 0 and await _estado(tid) == "pendiente"


async def test_pasarela_sin_respuesta_no_concluye_nada(monkeypatch):
    from core.billing.comprobacion import comprobar_cobros_pendientes

    pasarela = _Pasarela(falla=True)
    tid = await _preparar(monkeypatch, pasarela)
    await _pago(tid, "link-caido", horas=30)
    r = await comprobar_cobros_pendientes(tid)
    assert r["anulados"] == 0 and r["aplicados"] == 0 and await _estado(tid) == "pendiente"
