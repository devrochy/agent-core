"""HU-REF-05 (SPEC-55, ADR-0214) · eventos de pago de plan aplicado y de negocio completado.

- `billing.plan_payment_applied` sale de `aplicar_pago_de_periodo` solo con resultado APLICADO, una fila
  por pago, `dedupe_key=plan_paid:{payment_id}` y payload sin datos personales;
- el alta manual (`POST /admin/platform/tenants`) emite `provisioning.negocio_completado` con el
  `codigo_referido` y deduplica por el `tenant_id` del negocio nuevo;
- el primer pago de un alta manual entra por la puerta única (Gherkin «Puerta única»);
- `platform.period_paid` (canal panel) no cambia, y un consumidor que falla no afecta al pago.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from _api_helpers import api_headers
from sqlalchemy import func, select

pytestmark = [
    pytest.mark.aislamiento,  # eventos por negocio en el outbox (RLS forzada)
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

PAGO = "billing.plan_payment_applied"
ALTA = "provisioning.negocio_completado"


async def _negocio_nuevo() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = f"ref05-{uuid.uuid4().hex[:8]}"
    tid, _ = await onboard_tenant(name=f"Ref05 {slug}", slug=slug, sembrar_ejemplos=False, plan="free")
    return tid


async def _eventos(tid: uuid.UUID, topic: str) -> list[Any]:
    from core.db.models import DomainEvent
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            return list(
                (
                    await s.execute(
                        select(DomainEvent).where(DomainEvent.tenant_id == tid, DomainEvent.topic == topic)
                    )
                ).scalars()
            )


async def _pagar(tid: uuid.UUID, *, plan: str = "basic", provider: str = "asistente", ref: str | None = None):
    from core.billing.periodos import periodo_de
    from core.billing.service import aplicar_pago_de_periodo
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    ahora = datetime.now(UTC)
    periodo = periodo_de(f"ref05-{tid.hex[:6]}", ahora, ahora.day, desde_cero=True)
    async with tenant_scope(tid):
        async with get_session() as s:
            return await aplicar_pago_de_periodo(
                s, tid, plan_id=plan, periodo=periodo, provider=provider,
                provider_reference=ref or f"ref-{uuid.uuid4().hex[:8]}", now=ahora,
            )


async def test_pago_aplicado_emite_un_evento_por_pago_sin_datos_personales() -> None:
    tid = await _negocio_nuevo()
    ref = f"ref-{uuid.uuid4().hex[:8]}"
    r = await _pagar(tid, ref=ref)
    assert r.resultado == "aplicado"

    [ev] = await _eventos(tid, PAGO)
    assert ev.dedupe_key == f"plan_paid:{r.payment_id}"
    assert ev.status == "pendiente"
    p = ev.payload
    assert p["payment_id"] == str(r.payment_id) and p["plan_id"] == "basic"
    assert p["referencia"] == r.referencia and p["provider"] == "asistente"
    assert p["tenant_id"] == str(tid) and "monto" in p
    assert set(p) == {"payment_id", "plan_id", "referencia", "monto", "provider", "tenant_id", "occurred_at"}

    # Mismo pago otra vez: YA_APLICADO no emite nada nuevo (una fila por pago).
    r2 = await _pagar(tid, ref=ref)
    assert r2.resultado == "ya_aplicado"
    assert len(await _eventos(tid, PAGO)) == 1


async def test_pago_duplicado_del_periodo_no_emite() -> None:
    tid = await _negocio_nuevo()
    assert (await _pagar(tid)).resultado == "aplicado"
    segundo = await _pagar(tid)  # otro pago del mismo período: queda `duplicado`
    assert segundo.resultado == "duplicado"
    assert len(await _eventos(tid, PAGO)) == 1


async def test_un_consumidor_que_falla_no_afecta_al_pago() -> None:
    from core.composicion.core_handlers import ensure_core_handlers
    from core.shared.events import event_bus
    from core.tasks.domain_events_dispatch import dispatch_due_events

    tid = await _negocio_nuevo()

    async def roto(**_: Any) -> None:
        raise RuntimeError("consumidor roto")

    ensure_core_handlers()
    event_bus.subscribe(PAGO, roto)
    try:
        r = await _pagar(tid)
        await dispatch_due_events(limit=1000)
    finally:
        event_bus.unsubscribe_all([roto])
    assert r.resultado == "aplicado"  # el pago ya estaba confirmado en su transacción
    from core.db.models import SubscriptionPayment
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            estado = (
                await s.execute(select(SubscriptionPayment.status).where(SubscriptionPayment.id == r.payment_id))
            ).scalar_one()
    assert estado == "aprobado"


async def test_alta_manual_emite_negocio_completado_con_el_codigo(app_client, tenant_setup) -> None:
    t1, _t2 = tenant_setup
    master = await api_headers(app_client, t1)
    slug = f"ref05-{uuid.uuid4().hex[:8]}"
    r = await app_client.post(
        "/api/v1/admin/platform/tenants",
        json={"name": "Alta con código", "slug": slug, "codigo_referido": "  AMIGO-123 "},
        headers=master,
    )
    assert r.status_code == 201, r.text
    tid = uuid.UUID(r.json()["tenant_id"])

    [ev] = await _eventos(tid, ALTA)
    assert ev.dedupe_key == f"negocio_completado:{tid}"
    assert ev.payload["origen"] == "manual" and ev.payload["codigo_referido"] == "AMIGO-123"
    assert ev.payload["plan_id"] == "free"
    assert "admin_email" not in ev.payload

    # Mismo slug otra vez (alta idempotente): no hay negocio nuevo, no se emite ni se atribuye nada.
    r2 = await app_client.post(
        "/api/v1/admin/platform/tenants",
        json={"name": "Alta con código", "slug": slug, "codigo_referido": "OTRO"},
        headers=master,
    )
    assert r2.status_code == 201, r2.text
    assert len(await _eventos(tid, ALTA)) == 1

    # Sin pagos registrados por el alta; el primer pago entra por la puerta única.
    from core.db.models import SubscriptionPayment
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            pagos = (
                await s.execute(select(func.count()).select_from(SubscriptionPayment).where(SubscriptionPayment.tenant_id == tid))
            ).scalar_one()
    assert pagos == 0
    assert (await _pagar(tid, plan="basic", provider="wompi")).resultado == "aplicado"
    [pago] = await _eventos(tid, PAGO)
    assert pago.payload["provider"] == "wompi"


async def test_alta_manual_sin_codigo_lleva_codigo_nulo(app_client, tenant_setup) -> None:
    t1, _t2 = tenant_setup
    master = await api_headers(app_client, t1)
    r = await app_client.post(
        "/api/v1/admin/platform/tenants",
        json={"name": "Alta sin código", "slug": f"ref05-{uuid.uuid4().hex[:8]}"},
        headers=master,
    )
    assert r.status_code == 201, r.text
    [ev] = await _eventos(uuid.UUID(r.json()["tenant_id"]), ALTA)
    assert ev.payload["codigo_referido"] is None


async def test_el_evento_de_un_negocio_no_lo_ve_otro() -> None:
    from core.db.models import DomainEvent
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    a, b = await _negocio_nuevo(), await _negocio_nuevo()
    await _pagar(a)
    assert len(await _eventos(a, PAGO)) == 1
    # Bajo el scope de B, sin filtrar por tenant: la RLS es la que oculta el evento de A.
    async with tenant_scope(b):
        async with get_session() as s:
            vistos = (await s.execute(select(DomainEvent.tenant_id).where(DomainEvent.topic == PAGO))).scalars().all()
    assert a not in vistos


async def test_si_falla_la_emision_del_alta_manual_el_negocio_se_crea_con_alerta(
    app_client, tenant_setup, monkeypatch
) -> None:
    alertas: list[tuple[str, str]] = []

    async def alerta(titulo: str, detalle: str, severity: str = "warning") -> None:
        alertas.append((titulo, severity))

    async def falla(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("outbox caído")

    monkeypatch.setattr("core.shared.alerts.send_alert", alerta)
    monkeypatch.setattr("core.events.outbox.emit_domain", falla)
    t1, _t2 = tenant_setup
    master = await api_headers(app_client, t1)
    r = await app_client.post(
        "/api/v1/admin/platform/tenants",
        json={"name": "Alta sin evento", "slug": f"ref05-{uuid.uuid4().hex[:8]}", "codigo_referido": "X1"},
        headers=master,
    )
    assert r.status_code == 201, r.text
    assert any(p.startswith("referido:") for p in r.json()["steps"])
    assert alertas and alertas[0][1] == "critical"
    assert await _eventos(uuid.UUID(r.json()["tenant_id"]), ALTA) == []
