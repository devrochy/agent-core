"""Comprobación activa de los links pendientes del pack de pagos (2026-12-10).

En test el pago de un link de solo uso quedó aprobado en Wompi, el webhook llegó a una URL que lo ignoró y la
transacción siguió `pendiente`: ni el link se podía pagar otra vez ni nada lo recuperaba. Ahora se le pregunta a Wompi.

Sesión y proveedor son falsos: lo que se prueba es la decisión (qué se consulta, qué se aplica, qué no).
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pack_payments.comprobacion as comprobacion
import pack_payments.module as module_mod
import pack_payments.proveedor as proveedor_mod
import pytest
from pack_payments import payments as payments_mod
from pack_payments.providers import wompi as wompi_mod
from pack_payments.providers.base import PaymentRequestRejected, TransaccionDeLink
from pack_payments.providers.wompi import WompiProvider

TENANT = uuid.UUID("10000000-0000-0000-0000-0000000000b2")


# ------------------------------------------------------------------ proveedor
class _Http:
    def __init__(self, paginas):
        self.paginas = list(paginas)
        self.llamadas = []

    async def request(self, method, url, *, params=None, headers=None, timeout=None, **_kw):
        self.llamadas.append((method, url, params))
        return self.paginas.pop(0)


def _tx(link, status="APPROVED", cents=29_900_000, id_="t1"):
    return {"id": id_, "payment_link_id": link, "status": status, "amount_in_cents": cents}


def _proveedor(paginas):
    http = _Http(paginas)
    return WompiProvider("pub", "prv", "evt", sandbox=True, http=http), http


@pytest.mark.asyncio
async def test_consulta_filtra_por_link_y_normaliza_el_estado():
    p, http = _proveedor(
        [{"status": 200, "data": {"data": [_tx("L1"), _tx("otro", id_="t2"), _tx("L1", "DECLINED", id_="t3")]}}]
    )
    ahora = datetime(2026, 12, 10, tzinfo=UTC)
    r = await p.transacciones_de_links({"L1"}, desde=ahora - timedelta(days=1), hasta=ahora)
    assert [(t.id, t.status, t.amount_in_cents) for t in r["L1"]] == [
        ("t1", "aprobado", 29_900_000),
        ("t3", "rechazado", 29_900_000),
    ]
    assert "otro" not in r
    metodo, url, params = http.llamadas[0]
    assert metodo == "GET" and url.endswith("/transactions")
    assert params["from_date"] == "2026-12-09" and params["until_date"] == "2026-12-10"


@pytest.mark.asyncio
async def test_consulta_pagina_hasta_una_pagina_corta(monkeypatch):
    monkeypatch.setattr(wompi_mod, "_TAMANO_PAGINA", 2)
    p, http = _proveedor(
        [
            {"status": 200, "data": {"data": [_tx("x", id_="a"), _tx("x", id_="b")]}},
            {"status": 200, "data": {"data": [_tx("L1", id_="c")]}},
        ]
    )
    ahora = datetime(2026, 12, 10, tzinfo=UTC)
    r = await p.transacciones_de_links({"L1"}, desde=ahora, hasta=ahora)
    assert [t.id for t in r["L1"]] == ["c"] and len(http.llamadas) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("respuesta", [{"status": 503, "data": {}}, {"error": "timeout"}])
async def test_consulta_que_falla_lanza_y_no_devuelve_nada(respuesta):
    from core.shared.exceptions import PluginError

    p, _ = _proveedor([respuesta])
    ahora = datetime(2026, 12, 10, tzinfo=UTC)
    with pytest.raises((PaymentRequestRejected, PluginError)):
        await p.transacciones_de_links({"L1"}, desde=ahora, hasta=ahora)


# ------------------------------------------------------------------ comprobación
class _Result:
    def __init__(self, filas):
        self._filas = filas

    def scalars(self):
        return self

    def all(self):
        return self._filas


@pytest.fixture
def entorno(monkeypatch):
    """Una transacción pendiente de 299.000 y un proveedor que responde lo que cada prueba le ponga."""
    ahora = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    tx = SimpleNamespace(
        reference="sub-1",
        provider_reference="L1",
        cuenta_id=None,
        created_at=ahora - timedelta(hours=2),
    )
    aplicados: list[tuple] = []
    estado = SimpleNamespace(consulta={}, falla=None, filas=[tx], consultas=0)

    class _Sesion:
        async def execute(self, _stmt):
            return _Result(estado.filas)

    @asynccontextmanager
    async def _get_session():
        yield _Sesion()

    class _Proveedor:
        provider_name = "wompi"

        async def transacciones_de_links(self, links, *, desde, hasta):
            estado.consultas += 1
            if estado.falla:
                raise estado.falla
            return estado.consulta

    async def _aplicar(evento, raw, provider_name, *, cuenta_id=None):
        aplicados.append((evento, raw, cuenta_id))
        return SimpleNamespace(status="aprobado")

    async def _tenant_config():
        return SimpleNamespace()

    monkeypatch.setattr(comprobacion, "get_session", _get_session)
    monkeypatch.setattr(comprobacion, "get_current_tenant_id", lambda: TENANT)
    monkeypatch.setattr(module_mod, "_apply_webhook_event", _aplicar)
    monkeypatch.setattr(proveedor_mod, "build_provider", lambda _config: _Proveedor())
    monkeypatch.setattr(proveedor_mod, "tenant_config", _tenant_config)
    return SimpleNamespace(ahora=ahora, estado=estado, aplicados=aplicados)


@pytest.mark.asyncio
async def test_aplica_lo_aprobado_con_el_monto_de_wompi(entorno):
    entorno.estado.consulta = {"L1": [TransaccionDeLink("t9", "aprobado", 29_900_000)]}
    r = await comprobacion.comprobar_pendientes(ahora=entorno.ahora)
    assert r == {"pendientes": 1, "aplicados": 1}
    evento, raw, cuenta = entorno.aplicados[0]
    assert (evento.status, evento.provider_reference, evento.reference) == ("aprobado", "L1", "sub-1")
    assert evento.amount == 299_000.0 and cuenta is None
    assert raw["origen"] == "comprobacion_activa" and raw["transaction_id"] == "t9"


@pytest.mark.asyncio
async def test_no_aplica_rechazadas_pendientes_ni_links_sin_transacciones(entorno):
    entorno.estado.consulta = {"L1": [TransaccionDeLink("t1", "rechazado", 29_900_000)]}
    assert (await comprobacion.comprobar_pendientes(ahora=entorno.ahora))["aplicados"] == 0
    entorno.estado.consulta = {"L1": [TransaccionDeLink("t1", "pendiente", None)]}
    assert (await comprobacion.comprobar_pendientes(ahora=entorno.ahora))["aplicados"] == 0
    entorno.estado.consulta = {}
    assert (await comprobacion.comprobar_pendientes(ahora=entorno.ahora))["aplicados"] == 0
    assert entorno.aplicados == []


@pytest.mark.asyncio
async def test_si_wompi_no_responde_no_se_concluye_nada(entorno):
    entorno.estado.falla = PaymentRequestRejected("Wompi respondió 503")
    r = await comprobacion.comprobar_pendientes(ahora=entorno.ahora)
    assert r == {"pendientes": 1, "aplicados": 0} and entorno.aplicados == []


@pytest.mark.asyncio
async def test_sin_pendientes_no_consulta_a_wompi(entorno):
    entorno.estado.filas = []
    r = await comprobacion.comprobar_pendientes(ahora=entorno.ahora)
    assert r == {"pendientes": 0, "aplicados": 0} and entorno.estado.consultas == 0


@pytest.mark.asyncio
async def test_un_pago_aprobado_por_otro_monto_lo_decide_la_puerta_del_webhook(entorno, monkeypatch):
    """El monto no se juzga aquí: `_apply_webhook_event` lo compara y, si difiere, no confirma (no cuenta como aplicado)."""

    async def _aplicar(evento, raw, provider_name, *, cuenta_id=None):
        return SimpleNamespace(status="monto_distinto")

    monkeypatch.setattr(module_mod, "_apply_webhook_event", _aplicar)
    entorno.estado.consulta = {"L1": [TransaccionDeLink("t9", "aprobado", 100)]}
    assert (await comprobacion.comprobar_pendientes(ahora=entorno.ahora))["aplicados"] == 0


# ------------------------------------------------------------------ create_link
@pytest.mark.asyncio
async def test_create_link_no_devuelve_el_link_de_un_pago_que_wompi_ya_aprobo(monkeypatch):
    """El cliente pidió «otro link» y ya había pagado: se recupera el pago y se responde que ya está pagado."""
    pendiente = SimpleNamespace(status="pendiente", deleted_at=None)
    pagada = SimpleNamespace(status="aprobado", deleted_at=None)
    lecturas = iter([[pendiente], [pagada]])

    async def _transacciones(_reference):
        return next(lecturas)

    async def _comprobar(*, referencia=None, ahora=None):
        return {"pendientes": 1, "aplicados": 1}

    monkeypatch.setattr(payments_mod, "_transacciones", _transacciones)
    monkeypatch.setattr(comprobacion, "comprobar_pendientes", _comprobar)
    with pytest.raises(payments_mod.PaymentCapabilityError) as exc:
        await payments_mod.WompiPaymentCapability().create_link(reference="sub-1", amount=299_000.0)
    assert exc.value.code == payments_mod.YA_PAGADO
