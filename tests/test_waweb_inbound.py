"""Publicación del inbound de `waweb` con media (ADR-0196)."""

from __future__ import annotations

import base64
import json
import uuid

import pytest

from core.waweb import inbound as inbound_mod


class FakeRedis:
    def __init__(self) -> None:
        self.sets: list[tuple[str, str, int | None]] = []
        self.xadds: list[tuple[str, dict[str, str]]] = []

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.sets.append((key, value, ex))

    async def xadd(self, stream: str, fields: dict[str, str]) -> str:
        self.xadds.append((stream, fields))
        return "1-0"


@pytest.fixture()
def redis_falso(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    falso = FakeRedis()
    monkeypatch.setattr(inbound_mod, "get_redis", lambda: falso)

    async def _claim(*_a, **_k) -> bool:  # type: ignore[no-untyped-def]
        return True

    monkeypatch.setattr(inbound_mod, "claim_message_once", _claim)
    return falso


async def test_audio_se_guarda_en_redis_y_al_stream_va_el_descriptor(
    redis_falso: FakeRedis,
) -> None:
    tid = uuid.uuid4()

    aceptado = await inbound_mod.publish_inbound(
        tenant_id=tid,
        connection_external_id="waweb:1",
        sender="573001112233",
        text="",
        wamid="W-AUDIO",
        media=[{"type": "audio/ogg", "data": b"voz", "seconds": 2, "ptt": True}],
    )

    assert aceptado is True
    assert len(redis_falso.sets) == 1
    clave, valor, ttl = redis_falso.sets[0]
    assert clave == f"waweb:media:{tid}:W-AUDIO:0"
    assert base64.b64decode(valor) == b"voz"
    assert ttl == inbound_mod._MEDIA_TTL_S

    _stream, fields = redis_falso.xadds[0]
    media = json.loads(fields["media"])
    assert media == [
        {
            "type": "audio/ogg",
            "seconds": 2,
            "ptt": True,
            "redis_key": f"waweb:media:{tid}:W-AUDIO:0",
            "bytes": 3,
        }
    ]


async def test_imagen_con_caption_se_publica_sin_bytes_en_el_stream(
    redis_falso: FakeRedis,
) -> None:
    tid = uuid.uuid4()

    await inbound_mod.publish_inbound(
        tenant_id=tid,
        connection_external_id="waweb:1",
        sender="573001112233",
        text="¿Tienen este?",
        wamid="W-IMG",
        media=[{"type": "image/jpeg", "data": b"foto", "caption": "¿Tienen este?"}],
    )

    media = json.loads(redis_falso.xadds[0][1]["media"])
    assert media[0]["redis_key"] == f"waweb:media:{tid}:W-IMG:0"
    assert "data" not in media[0]
    assert redis_falso.xadds[0][1]["content"] == "¿Tienen este?"


async def test_error_de_descarga_se_publica_sin_key(redis_falso: FakeRedis) -> None:
    await inbound_mod.publish_inbound(
        tenant_id=uuid.uuid4(),
        connection_external_id="waweb:1",
        sender="573001112233",
        text="",
        wamid="W-ERR",
        media=[{"type": "audio/ogg", "error": "download_failed"}],
    )

    media = json.loads(redis_falso.xadds[0][1]["media"])
    assert media[0]["error"] == "download_failed"
    assert "redis_key" not in media[0]
    assert redis_falso.sets == []


@pytest.mark.parametrize(("mime", "wamid"), [("audio/ogg", "W-AUDIO-SIN-TOPE"), ("image/jpeg", "W-IMG-SIN-TOPE")])
async def test_media_no_se_descarta_por_cuota(
    redis_falso: FakeRedis, monkeypatch: pytest.MonkeyPatch, mime: str, wamid: str
) -> None:
    """HU-BILL-18 (ADR-0208 §1): ya no hay tope de audios ni de imágenes; la media entra siempre y el
    crédito del mes la cobra. Ni siquiera se consulta una cuota."""

    async def _no_se_consulta(*_a, **_k) -> bool:  # type: ignore[no-untyped-def]
        raise AssertionError("la media no consulta cuotas")

    monkeypatch.setattr("core.billing.enforcement.check_metric", _no_se_consulta)
    monkeypatch.setattr("core.billing.enforcement.quota_decision", _no_se_consulta)

    aceptado = await inbound_mod.publish_inbound(
        tenant_id=uuid.uuid4(),
        connection_external_id="waweb:1",
        sender="573001112233",
        text="",
        wamid=wamid,
        media=[{"type": mime, "data": b"bytes"}],
    )

    assert aceptado is True
    assert len(redis_falso.xadds) == 1
    assert json.loads(redis_falso.xadds[0][1]["media"])[0]["type"] == mime


@pytest.mark.parametrize(
    ("sender", "esperado"),
    [
        ("573001112233", "whatsapp:+573001112233"),
        ("+573001112233", "whatsapp:+573001112233"),
        ("123456789012345", "whatsapp:+123456789012345"),
        ("988877766655544@lid", "whatsapp:988877766655544@lid"),
    ],
)
async def test_el_id_del_cliente_lleva_el_servidor_solo_si_es_un_lid(
    redis_falso: FakeRedis, sender: str, esperado: str
) -> None:
    """Un teléfono sigue como `whatsapp:+<dígitos>`; un LID sin teléfono conserva `@lid` (HU-CONN-34)."""
    await inbound_mod.publish_inbound(
        tenant_id=uuid.uuid4(),
        connection_external_id="waweb:1",
        sender=sender,
        text="hola",
        wamid="W-1",
    )

    assert redis_falso.xadds[0][1]["customer_external_id"] == esperado
