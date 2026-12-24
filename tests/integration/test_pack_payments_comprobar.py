"""Vencimiento propio del link y `comprobar(referencias)` (adenda 2026-12-23 de ADR-0067), contra Postgres."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from test_pack_payments_link_vencido import _negocio

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
    pytest.mark.aislamiento,
]


class _Proveedor:
    provider_name = "simulado"

    def __init__(self) -> None:
        self.creados: list[datetime | None] = []
        self.hechas: dict[str, list[Any]] = {}
        self.consultas: list[set[str]] = []
        self.falla: Exception | None = None

    async def create_payment_link(self, *, reference, amount, currency, expires_in_hours, expires_at=None):  # type: ignore[no-untyped-def]
        from pack_payments.providers.base import PaymentLinkResult

        self.creados.append(expires_at)
        n = f"{reference}-{len(self.creados)}-{id(self)}"
        return PaymentLinkResult(provider_reference=n, payment_link_url=f"https://pagos.simulados/{n}")

    async def transacciones_de_links(self, links, *, desde, hasta):  # type: ignore[no-untyped-def]
        self.consultas.append(links)
        if self.falla is not None:
            raise self.falla
        return {k: v for k, v in self.hechas.items() if k in links}


@pytest.fixture()
def proveedor(monkeypatch):  # type: ignore[no-untyped-def]
    import pack_payments.payments as capacidad
    import pack_payments.proveedor as fabrica
    from pack_payments.config import PaymentsConfig

    falso = _Proveedor()
    config = PaymentsConfig.model_validate(
        {"public_key": "pub_test_x", "private_key": "prv_test_x", "events_secret": "test_x", "sandbox": True}
    )

    async def _config():  # type: ignore[no-untyped-def]
        return config

    for modulo in (capacidad, fabrica):
        monkeypatch.setattr(modulo, "tenant_config", _config)
        monkeypatch.setattr(modulo, "build_provider", lambda _c: falso)
    return falso


async def _link(reference: str, *, amount: float = 200_000, **k: Any) -> Any:
    from pack_payments.models import PaymentTransaction
    from pack_payments.payments import WompiPaymentCapability

    from core.db.session import get_session

    await WompiPaymentCapability().create_link(reference=reference, amount=amount, **k)
    async with get_session() as s:
        return (
            await s.execute(
                select(PaymentTransaction).where(
                    PaymentTransaction.reference == reference, PaymentTransaction.deleted_at.is_(None)
                )
            )
        ).scalar_one()


def _hecha(estado: str, cents: int | None = 20_000_000) -> Any:
    from pack_payments.providers.base import TransaccionDeLink

    return TransaccionDeLink(id="trx", status=estado, amount_in_cents=cents)


async def _comprobar(*referencias: str) -> dict[str, Any]:
    from pack_payments.comprobacion import comprobar_referencias

    return await comprobar_referencias(list(referencias))


async def test_el_link_vence_cuando_lo_pide_el_cobro(proveedor) -> None:  # type: ignore[no-untyped-def]
    from core.payments import SIN_TIEMPO, PaymentCapabilityError
    from core.shared.tenant import tenant_scope

    async with tenant_scope(await _negocio()):
        ahora = datetime.now(UTC)
        fin = ahora + timedelta(minutes=60)
        t = await _link("T-1", expires_at=fin)
        assert proveedor.creados == [fin] and t.expires_at == fin
        assert (await _link("T-1", expires_at=fin)).id == t.id  # el mismo, no otro
        # Un link que viviría más que lo pedido no sirve: se reemplaza.
        corto = ahora + timedelta(minutes=30)
        assert (await _link("T-1", expires_at=corto)).expires_at == corto
        with pytest.raises(PaymentCapabilityError) as exc:
            await _link("T-2", expires_at=ahora + timedelta(minutes=10))
        assert exc.value.code == SIN_TIEMPO and len(proveedor.creados) == 2
        assert (await _link("T-3")).expires_at is None and proveedor.creados[-1] is None


async def test_con_poco_tiempo_se_devuelve_el_que_todavia_sirve(proveedor) -> None:  # type: ignore[no-untyped-def]
    from pack_payments.models import PaymentTransaction

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(await _negocio()):
        t = await _link("T-1", expires_at=datetime.now(UTC) + timedelta(minutes=60))
        pronto = datetime.now(UTC) + timedelta(minutes=5)
        async with get_session() as s:
            await s.execute(update(PaymentTransaction).where(PaymentTransaction.id == t.id).values(expires_at=pronto))
        assert (await _link("T-1", expires_at=pronto)).id == t.id
        assert len(proveedor.creados) == 1


async def test_comprobar_mira_rechazadas_y_reemplazadas_y_aplica_lo_aprobado(proveedor) -> None:  # type: ignore[no-untyped-def]
    from pack_payments.models import PaymentTransaction

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(await _negocio()):
        rechazada, vieja = await _link("A"), await _link("B")
        async with get_session() as s:
            await s.execute(update(PaymentTransaction).where(PaymentTransaction.id == rechazada.id).values(status="rechazado"))
            await s.execute(
                update(PaymentTransaction).where(PaymentTransaction.id == vieja.id).values(deleted_at=datetime.now(UTC))
            )
        await _link("B", amount=210_000)
        proceso, nada = await _link("C"), await _link("D")
        otro_monto = await _link("E")
        proveedor.hechas = {
            rechazada.provider_reference: [_hecha("rechazado"), _hecha("aprobado")],
            vieja.provider_reference: [_hecha("aprobado")],
            proceso.provider_reference: [_hecha("rechazado"), _hecha("pendiente")],
            otro_monto.provider_reference: [_hecha("aprobado", 100)],
        }
        r = await _comprobar("A", "B", "C", "D", "E", "NUNCA")
        assert {k: v.estado for k, v in r.items()} == {
            "A": "aprobado", "B": "aprobado", "C": "en_proceso", "D": "sin_pago", "E": "monto_distinto", "NUNCA": "sin_pago",
        }
        assert (r["A"].monto, r["A"].pago) == (200_000, rechazada.provider_reference)
        assert r["B"].pago == vieja.provider_reference
        assert len(proveedor.consultas) == 1  # una por cuenta, no una por cobro
        assert nada.provider_reference in proveedor.consultas[0]
        # Lo que ya quedó guardado se responde sin volver a preguntar.
        assert (await _comprobar("A", "E"))["A"].estado == "aprobado" and len(proveedor.consultas) == 1


async def test_sin_respuesta_o_con_la_lista_incompleta_no_se_dice_que_no_hay_pago(proveedor) -> None:  # type: ignore[no-untyped-def]
    from pack_payments.providers.base import ConsultaIncompleta, PaymentRequestRejected

    from core.shared.tenant import tenant_scope

    async with tenant_scope(await _negocio()):
        a, _b = await _link("A"), await _link("B")
        proveedor.falla = PaymentRequestRejected("503")
        assert {v.estado for v in (await _comprobar("A", "B")).values()} == {"desconocido"}
        proveedor.falla = ConsultaIncompleta({a.provider_reference: [_hecha("aprobado")]})
        assert {k: v.estado for k, v in (await _comprobar("A", "B")).items()} == {"A": "aprobado", "B": "desconocido"}


async def test_otro_negocio_no_ve_el_cobro(proveedor) -> None:  # type: ignore[no-untyped-def]
    from core.shared.tenant import tenant_scope

    async with tenant_scope(await _negocio()):
        t = await _link("A")
        proveedor.hechas = {t.provider_reference: [_hecha("aprobado")]}
    async with tenant_scope(await _negocio()):
        assert (await _comprobar("A"))["A"].estado == "sin_pago"
        assert proveedor.consultas == []


async def test_un_pago_confirmado_no_retrocede(proveedor) -> None:  # type: ignore[no-untyped-def]
    from pack_payments.module import _apply_webhook_event
    from pack_payments.providers.base import WebhookEvent

    from core.shared.tenant import tenant_scope

    async with tenant_scope(await _negocio()):
        t = await _link("A")
        for estado in ("aprobado", "rechazado", "pendiente"):
            evento = WebhookEvent(
                reference="A", provider_reference=t.provider_reference, status=estado, raw={}, amount=200_000
            )
            queda = await _apply_webhook_event(evento, {}, "simulado")
            assert queda is not None and queda.status == "aprobado"


async def test_el_nucleo_pregunta_por_el_registro_aunque_la_capacidad_no_este_activa(proveedor, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """El camino del cron: en el worker nadie activó Pagos y el negocio puede haber apagado el pago en línea."""
    import core.payments as nucleo
    from core.payments import PaymentRegistry, comprobar
    from core.shared.tenant import tenant_scope

    vacio = PaymentRegistry()
    monkeypatch.setattr(nucleo, "payment_registry", vacio)

    async def _activa() -> None:
        from pack_payments.payments import WompiPaymentCapability

        vacio.register("pack_payments", WompiPaymentCapability())

    async with tenant_scope(await _negocio()):
        t = await _link("A")
        proveedor.hechas = {t.provider_reference: [_hecha("aprobado")]}
        from core.payments import tipos_servicio

        monkeypatch.setattr(tipos_servicio, "asegurar_capacidad", _activa)
        assert (await comprobar(["A"]))["A"].estado == "aprobado"
        assert await comprobar([]) == {}
        vacio.unregister("pack_payments")

        async def _nada() -> None:
            return None

        monkeypatch.setattr(tipos_servicio, "asegurar_capacidad", _nada)
        assert (await comprobar(["A"]))["A"].estado == "desconocido"
