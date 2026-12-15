"""Verificación de Turnstile del core (`core.security.turnstile`): solo endurece con hostname y acción, siempre falla cerrado."""

from __future__ import annotations

from typing import Any

import pytest

from core.security import turnstile


class _Http:
    def __init__(self, respuesta: dict[str, Any]) -> None:
        self.respuesta = respuesta
        self.llamadas: list[dict[str, Any]] = []

    async def request(self, metodo: str, url: str, **kw: Any) -> dict[str, Any]:
        self.llamadas.append({"metodo": metodo, "url": url, **kw})
        return self.respuesta


def _con(monkeypatch: pytest.MonkeyPatch, respuesta: dict[str, Any]) -> _Http:
    http = _Http(respuesta)
    monkeypatch.setattr(turnstile, "plugin_http", lambda _red: http)
    return http


@pytest.mark.asyncio
async def test_sin_token_no_sale_a_la_red(monkeypatch: pytest.MonkeyPatch) -> None:
    http = _con(monkeypatch, {"data": {"success": True}})
    assert await turnstile.verificar("", "sec", None) is False
    assert http.llamadas == []


@pytest.mark.asyncio
async def test_sin_hostname_ni_accion_solo_cuenta_success(monkeypatch: pytest.MonkeyPatch) -> None:
    http = _con(monkeypatch, {"data": {"success": True, "hostname": "cualquiera.com"}})
    assert await turnstile.verificar("tok", "sec", "1.2.3.4") is True
    assert http.llamadas[0]["data"] == {"secret": "sec", "response": "tok", "remoteip": "1.2.3.4"}
    _con(monkeypatch, {"data": {"success": False}})
    assert await turnstile.verificar("tok", "sec", None) is False
    _con(monkeypatch, {"error": "timeout"})
    assert await turnstile.verificar("tok", "sec", None) is False
    _con(monkeypatch, {"data": ["no es un dict"]})
    assert await turnstile.verificar("tok", "sec", None) is False


@pytest.mark.asyncio
async def test_el_hostname_debe_estar_en_la_lista(monkeypatch: pytest.MonkeyPatch) -> None:
    _con(monkeypatch, {"data": {"success": True, "hostname": "Propiedades.Example.com"}})
    assert await turnstile.verificar("t", "s", None, hostnames=["https://propiedades.example.com/pagina"]) is True
    assert await turnstile.verificar("t", "s", None, hostnames=["propiedades.example.com"]) is True
    assert await turnstile.verificar("t", "s", None, hostnames=["otra.com"]) is False
    assert await turnstile.verificar("t", "s", None, hostnames=[]) is False  # lista vacía: nadie pasa
    _con(monkeypatch, {"data": {"success": True}})  # Cloudflare no devolvió hostname
    assert await turnstile.verificar("t", "s", None, hostnames=["propiedades.example.com"]) is False


@pytest.mark.asyncio
async def test_la_accion_debe_coincidir(monkeypatch: pytest.MonkeyPatch) -> None:
    _con(monkeypatch, {"data": {"success": True, "hostname": "a.com", "action": "captacion_inmueble"}})
    assert await turnstile.verificar("t", "s", None, hostnames=["a.com"], action="captacion_inmueble") is True
    assert await turnstile.verificar("t", "s", None, hostnames=["a.com"], action="otra") is False
    _con(monkeypatch, {"data": {"success": True, "hostname": "a.com"}})
    assert await turnstile.verificar("t", "s", None, action="captacion_inmueble") is False


def test_hostname_de_acepta_origen_o_dominio() -> None:
    assert turnstile.hostname_de("https://A.com:8443/x") == "a.com"
    assert turnstile.hostname_de("a.com") == "a.com"
    assert turnstile.hostname_de("  ") == ""
