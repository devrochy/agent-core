"""Un pago del plan que Wompi entrega a la URL equivocada se aplica igual y se avisa (ADR-0224).

Genéricos: tenants desechables por test; sin red (proveedor falso con la firma real de Wompi).
"""

from __future__ import annotations

import hashlib
import os
import uuid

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

_SECRETO = "wh-secret"


class _Proveedor:
    """Crea links sin red y verifica/parsea con el algoritmo REAL de Wompi."""

    provider_name = "wompi"
    events_secret = _SECRETO

    def __init__(self):
        from core.billing.providers.wompi import WompiBillingProvider

        self._real = WompiBillingProvider(public_key="pub", private_key="prv", events_secret=_SECRETO, sandbox=True)

    async def create_payment_link(self, *, reference, amount_cop, expires_in_hours=24, plan_name=""):
        from core.billing.providers.base import PaymentLink

        return PaymentLink(provider_reference=f"link-{reference}", url=f"https://checkout.test/{reference}")

    def verify_webhook_signature(self, payload):
        return self._real.verify_webhook_signature(payload)

    def parse_webhook_event(self, payload):
        return self._real.parse_webhook_event(payload)


def _evento(link: str, secreto: str = _SECRETO, centavos: int = 12_900_000, tx: str | None = None) -> dict:
    timestamp = 1700000000
    tx = tx or f"tx-{uuid.uuid4().hex[:8]}"
    checksum = hashlib.sha256((tx + "APPROVED" + str(centavos) + str(timestamp) + secreto).encode()).hexdigest()
    return {
        "signature": {
            "properties": ["transaction.id", "transaction.status", "transaction.amount_in_cents"],
            "checksum": checksum,
        },
        "timestamp": timestamp,
        "data": {
            "transaction": {"id": tx, "payment_link_id": link, "status": "APPROVED", "amount_in_cents": centavos}
        },
    }


async def _negocio_con_cobro(monkeypatch):
    """Negocio con un cobro pendiente de `basic`. Devuelve (tenant_id, link, alertas)."""
    from _habilidades import onboard_tenant

    from core.billing import checkout
    from core.config import get_settings
    from core.db.models import SubscriptionPayment
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    proveedor = _Proveedor()
    monkeypatch.setattr(checkout, "get_billing_provider", lambda: proveedor)
    monkeypatch.setattr("core.billing.comprobacion.get_billing_provider", lambda: proveedor)
    monkeypatch.setattr("core.billing.providers.get_billing_provider", lambda: proveedor)
    settings = get_settings()
    monkeypatch.setattr(settings, "wompi_billing_events_secret", _SECRETO, raising=False)
    monkeypatch.setattr(settings, "billing_provider", "wompi", raising=False)
    alertas: list[str] = []

    async def _alerta(key, title, detail, **kw):
        alertas.append(key)

    monkeypatch.setattr("core.shared.alerts.send_alert_once", _alerta)

    slug = f"alt-{uuid.uuid4().hex[:6]}"
    tid, _ = await onboard_tenant(name=f"Ruta alterna {slug}", slug=slug, business_description="Test genérico.")
    async with tenant_scope(tid):
        await checkout.start_subscription("basic")
        async with get_session() as session:
            link = (
                await session.execute(
                    select(SubscriptionPayment.provider_reference).where(SubscriptionPayment.tenant_id == tid)
                )
            ).scalar_one()
    return tid, slug, link, alertas


async def _estado_plan(tid) -> str:
    from core.billing.service import get_active_subscription

    return (await get_active_subscription(tid)).status


async def test_alias_sin_slug_aplica_el_pago_y_avisa(app_client, monkeypatch):
    tid, _slug, link, alertas = await _negocio_con_cobro(monkeypatch)
    r = await app_client.post("/webhooks/payments/wompi", json=_evento(link))
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert await _estado_plan(tid) == "active"
    assert alertas == ["billing_webhook_ruta_alterna:payments/wompi"]


async def test_alias_con_sufijo_de_mas_aplica_el_pago(app_client, monkeypatch):
    tid, _slug, link, alertas = await _negocio_con_cobro(monkeypatch)
    r = await app_client.post("/webhooks/billing/wompi/solvershub/123", json=_evento(link))
    assert r.status_code == 200
    assert await _estado_plan(tid) == "active"
    assert alertas == ["billing_webhook_ruta_alterna:billing/wompi/*"]


async def test_ruta_del_pack_sin_pedido_cae_a_la_plataforma(app_client, monkeypatch):
    """Es la URL que el dashboard tenía antes: `/webhooks/payments/wompi/<slug>` de un negocio con el link del plan."""
    tid, slug, link, alertas = await _negocio_con_cobro(monkeypatch)
    r = await app_client.post(f"/webhooks/payments/wompi/{slug}", json=_evento(link))
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert await _estado_plan(tid) == "active"
    assert alertas == ["billing_webhook_ruta_alterna:payments/wompi/{slug}"]


async def test_ruta_del_pack_con_slug_inexistente_cae_a_la_plataforma(app_client, monkeypatch):
    tid, _slug, link, alertas = await _negocio_con_cobro(monkeypatch)
    r = await app_client.post(f"/webhooks/payments/wompi/no-existe-{uuid.uuid4().hex[:6]}", json=_evento(link))
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert await _estado_plan(tid) == "active"
    assert len(alertas) == 1


async def test_ruta_de_cuenta_cae_a_la_plataforma(app_client, monkeypatch):
    tid, slug, link, alertas = await _negocio_con_cobro(monkeypatch)
    r = await app_client.post(f"/webhooks/payments/wompi/{slug}/{uuid.uuid4()}", json=_evento(link))
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert await _estado_plan(tid) == "active"
    assert alertas == ["billing_webhook_ruta_alterna:payments/wompi/{slug}/{cuenta}"]


async def test_firma_de_otro_secreto_no_aplica_por_ninguna_ruta(app_client, monkeypatch):
    tid, slug, link, alertas = await _negocio_con_cobro(monkeypatch)
    malo = _evento(link, secreto="secreto-malo")
    assert (await app_client.post("/webhooks/payments/wompi", json=malo)).status_code == 401
    assert (await app_client.post(f"/webhooks/payments/wompi/{slug}", json=malo)).json()["status"] == "ignored"
    assert await _estado_plan(tid) == "trialing"
    assert alertas == []


async def test_la_ruta_correcta_no_avisa(app_client, monkeypatch):
    tid, _slug, link, alertas = await _negocio_con_cobro(monkeypatch)
    r = await app_client.post("/webhooks/billing/wompi", json=_evento(link))
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert await _estado_plan(tid) == "active"
    assert alertas == []


async def test_el_reenvio_por_otra_ruta_no_duplica(app_client, monkeypatch):
    tid, slug, link, _alertas = await _negocio_con_cobro(monkeypatch)
    evento = _evento(link, tx="tx-fijo-" + uuid.uuid4().hex[:6])
    assert (await app_client.post("/webhooks/billing/wompi", json=evento)).status_code == 200
    r = await app_client.post(f"/webhooks/payments/wompi/{slug}", json=evento)
    assert r.status_code == 200
    assert await _estado_plan(tid) == "active"


async def test_un_link_que_no_es_del_plan_no_se_aplica_en_el_alias(app_client, monkeypatch):
    _tid, _slug, _link, alertas = await _negocio_con_cobro(monkeypatch)
    r = await app_client.post("/webhooks/payments/wompi", json=_evento("link-de-un-pedido"))
    assert r.status_code == 200 and r.json()["status"] == "ignored"
    assert alertas == []


async def test_el_alias_reenvia_al_negocio_lo_que_no_es_del_plan_y_avisa(app_client, monkeypatch):
    """Cuenta compartida: un pago del negocio que Wompi entrega al alias sin slug no se pierde (ADR-0224)."""
    from core.config import get_settings

    _tid, _slug, _link, alertas = await _negocio_con_cobro(monkeypatch)
    llamados: list[dict] = []

    async def reenviar(payload):
        llamados.append(payload)
        return "aplicado"

    monkeypatch.setattr("core.billing.enrutador.reenviar_al_negocio", reenviar)
    monkeypatch.setenv("BILLING_WOMPI_EVENTOS_TENANT", str(uuid.uuid4()))
    get_settings.cache_clear()
    try:
        r = await app_client.post("/webhooks/payments/wompi", json=_evento("link-de-un-pedido"))
        assert r.status_code == 200 and r.json()["status"] == "reenviado"
        assert len(llamados) == 1
        assert alertas == ["billing_webhook_ruta_alterna:payments/wompi"]
        r = await app_client.post("/webhooks/billing/wompi/solvershub/1", json=_evento("link-de-otro-pedido"))
        assert r.json()["status"] == "reenviado" and len(llamados) == 2
    finally:
        monkeypatch.delenv("BILLING_WOMPI_EVENTOS_TENANT", raising=False)
        get_settings.cache_clear()


async def test_la_ruta_correcta_reenvia_sin_avisar(app_client, monkeypatch):
    from core.config import get_settings

    _tid, _slug, _link, alertas = await _negocio_con_cobro(monkeypatch)

    async def reenviar(payload):
        return "aplicado"

    monkeypatch.setattr("core.billing.enrutador.reenviar_al_negocio", reenviar)
    monkeypatch.setenv("BILLING_WOMPI_EVENTOS_TENANT", str(uuid.uuid4()))
    get_settings.cache_clear()
    try:
        r = await app_client.post("/webhooks/billing/wompi", json=_evento("link-de-un-pedido"))
        assert r.status_code == 200 and r.json()["status"] == "reenviado"
        assert alertas == []
    finally:
        monkeypatch.delenv("BILLING_WOMPI_EVENTOS_TENANT", raising=False)
        get_settings.cache_clear()
