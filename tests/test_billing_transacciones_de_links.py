"""Consulta activa de transacciones de Wompi por link (comprobación de cobros pendientes)."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from core.billing.providers.base import BillingProviderError
from core.billing.providers.wompi import WompiBillingProvider

_DESDE = datetime(2026, 12, 1, tzinfo=UTC)
_HASTA = datetime(2026, 12, 3, tzinfo=UTC)


def _provider() -> WompiBillingProvider:
    return WompiBillingProvider(public_key="pub", private_key="prv", events_secret="s", sandbox=True)


def _cliente(monkeypatch, respuestas: list[httpx.Response], visto: list[httpx.Request]):
    cola = list(respuestas)

    def handler(request: httpx.Request) -> httpx.Response:
        visto.append(request)
        return cola.pop(0)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        "core.billing.providers.wompi.httpx.AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )


def _tx(i: int, link: str, status: str = "APPROVED", monto: int = 79_900_000) -> dict:
    return {"id": f"tx-{i}", "payment_link_id": link, "status": status, "amount_in_cents": monto}


@pytest.mark.asyncio
async def test_filtra_por_link_y_normaliza_estados(monkeypatch):
    visto: list[httpx.Request] = []
    datos = [_tx(1, "link-a"), _tx(2, "link-b"), _tx(3, "link-a", "DECLINED"), _tx(4, None)]
    _cliente(monkeypatch, [httpx.Response(200, json={"data": datos})], visto)
    r = await _provider().transacciones_de_links({"link-a"}, desde=_DESDE, hasta=_HASTA)
    assert r is not None and set(r) == {"link-a"}
    assert [(t.id, t.status) for t in r["link-a"]] == [("tx-1", "aprobado"), ("tx-3", "rechazado")]
    q = dict(visto[0].url.params)
    assert q["from_date"] == "2026-12-01" and q["until_date"] == "2026-12-03"
    assert q["page"] == "1" and q["page_size"] == "100"
    assert visto[0].headers["Authorization"] == "Bearer prv"


@pytest.mark.asyncio
async def test_pagina_hasta_una_pagina_corta(monkeypatch):
    visto: list[httpx.Request] = []
    llena = [_tx(i, "otro") for i in range(100)]
    _cliente(
        monkeypatch,
        [httpx.Response(200, json={"data": llena}), httpx.Response(200, json={"data": [_tx(500, "link-a")]})],
        visto,
    )
    r = await _provider().transacciones_de_links({"link-a"}, desde=_DESDE, hasta=_HASTA)
    assert r is not None and r["link-a"][0].id == "tx-500"
    assert [dict(v.url.params)["page"] for v in visto] == ["1", "2"]


@pytest.mark.asyncio
async def test_error_de_wompi_no_concluye_nada(monkeypatch):
    _cliente(monkeypatch, [httpx.Response(500, text="boom")], [])
    with pytest.raises(BillingProviderError):
        await _provider().transacciones_de_links({"link-a"}, desde=_DESDE, hasta=_HASTA)


@pytest.mark.asyncio
async def test_rango_demasiado_grande_queda_incompleto(monkeypatch):
    llena = [_tx(i, "otro") for i in range(100)]
    _cliente(monkeypatch, [httpx.Response(200, json={"data": llena}) for _ in range(10)], [])
    with pytest.raises(BillingProviderError):
        await _provider().transacciones_de_links({"link-a"}, desde=_DESDE, hasta=_HASTA)
