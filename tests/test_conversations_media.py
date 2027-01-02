"""Multimedia en el contrato de mensajes del panel (ADR-0196/0197)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from core.api.routers import conversations as router_mod


def _mensaje(**campos: object) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "direction": "inbound",
        "sender_type": "customer",
        "content": "[Nota de voz]",
        "status": "sent",
        "created_at": datetime.now(UTC),
        "template_name": None,
        "error_reason": None,
        "turn_id": None,
        "media_type": "audio/ogg",
        "media_url": "demo/media/entrantes/audio.ogg",
        "media_transcription": "hola, busco un casco",
    }
    base.update(campos)
    return SimpleNamespace(**base)


async def test_message_item_expone_media_y_firma_la_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(router_mod, "url_firmada", lambda key: f"https://api/files/{key}")

    items = await router_mod._message_items(
        object(), uuid.uuid4(), uuid.uuid4(), [_mensaje()]
    )

    assert len(items) == 1
    item = items[0]
    assert item.media_type == "audio/ogg"
    assert item.media_url == "https://api/files/demo/media/entrantes/audio.ogg"
    assert item.media_transcription == "hola, busco un casco"


async def test_message_item_respeta_url_externa(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(router_mod, "url_firmada", lambda key: f"https://api/files/{key}")

    items = await router_mod._message_items(
        object(),
        uuid.uuid4(),
        uuid.uuid4(),
        [_mensaje(media_type="image", media_url="https://cdn.example.com/foto.jpg", media_transcription=None)],
    )

    assert items[0].media_url == "https://cdn.example.com/foto.jpg"
    assert items[0].media_transcription is None


@pytest.fixture(autouse=True)
def _slug(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _demo(_tenant_id: uuid.UUID) -> str:
        return "demo"

    monkeypatch.setattr(router_mod, "tenant_slug", _demo)


@pytest.mark.parametrize(
    "valor",
    [
        "otro-negocio/media/entrantes/audio.ogg",
        "otro-negocio/catalog.json",
        "demo/facturas/f1.pdf",
        "demo/media",
        "demo/media-2/audio.ogg",
        "demo/media/../../otro-negocio/catalog.json",
    ],
)
async def test_solo_se_firma_la_carpeta_de_media_del_negocio(monkeypatch: pytest.MonkeyPatch, valor: str) -> None:
    monkeypatch.setattr(router_mod, "url_firmada", lambda key: "no debería firmarse")
    [item] = await router_mod._message_items(object(), uuid.uuid4(), uuid.uuid4(), [_mensaje(media_url=valor)])
    assert item.media_url is None


@pytest.mark.parametrize(
    ("valor", "esperado"),
    [
        ("https://api.twilio.com/media/1", "https://api.twilio.com/media/1"),
        ("otro-negocio/catalog.json", None),
        ("http://interno/archivo", None),
        ("", None),
        (None, None),
        ({"url": "x"}, None),
    ],
)
def test_del_canal_solo_se_guarda_un_enlace_https(valor: object, esperado: str | None) -> None:
    from core.orchestrator.consumer import _url_externa

    assert _url_externa(valor) == esperado


def test_media_url_ignora_keys_inseguras(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(router_mod, "url_firmada", lambda key: "no debería firmarse")

    assert router_mod._media_url(None, "demo/media") is None
    assert router_mod._media_url("../otro-tenant/secreto.ogg", "demo/media") is None
