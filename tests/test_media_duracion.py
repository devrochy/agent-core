"""Duración local del audio: sin ella, la transcripción con `gpt-4o-*-transcribe` se registraba con costo 0."""

from __future__ import annotations

import httpx
import pytest

from core.media import stt
from core.media.duracion import duracion_de_audio, duracion_ogg_opus


def _pagina(posicion: int, cuerpo: bytes = b"") -> bytes:
    return b"OggS\x00\x00" + posicion.to_bytes(8, "little") + bytes(12) + cuerpo


def _ogg(segundos: float, pre_skip: int = 312) -> bytes:
    cabecera = b"OpusHead\x01\x01" + pre_skip.to_bytes(2, "little") + bytes(7)
    return _pagina(0, cabecera) + _pagina(2**64 - 1) + _pagina(int(segundos * 48_000) + pre_skip, b"x" * 40)


def test_duracion_ogg_opus() -> None:
    assert duracion_ogg_opus(_ogg(12.5)) == pytest.approx(12.5)
    assert duracion_ogg_opus(b"no es audio") == 0.0
    assert duracion_ogg_opus(_ogg(3)[:20]) == 0.0
    # Última página sin posición: se usa la anterior que sí la trae.
    assert duracion_ogg_opus(_ogg(4) + _pagina(2**64 - 1)) == pytest.approx(4)


async def test_un_audio_imposible_de_medir_no_revienta() -> None:
    assert await duracion_de_audio(b"basura") == 0.0


async def test_openai_registra_costo_aunque_no_informe_la_duracion(monkeypatch: pytest.MonkeyPatch) -> None:
    transporte = httpx.MockTransport(lambda _r: httpx.Response(200, json={"text": "hola"}))
    original = httpx.AsyncClient
    monkeypatch.setattr(stt.httpx, "AsyncClient", lambda **k: original(transport=transporte, **k))
    r = await stt.transcribir_audio(
        _ogg(60), "audio/ogg", provider="openai", model="gpt-4o-mini-transcribe", api_key="sk-prueba"
    )
    assert r.text == "hola" and r.duration_s == pytest.approx(60)
    assert r.cost_usd == pytest.approx(0.003)
