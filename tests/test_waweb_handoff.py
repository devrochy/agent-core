"""Tests puros del handoff de salida del canal `waweb` (ADR-0074).

Simula el connector con un Redis falso: no requiere red ni el socket real.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from agentcore_channel_waweb import adapters

from core.waweb import handoff


class FakeRedis:
    def __init__(self, reply: dict[str, Any] | None = None, timeout: bool = False) -> None:
        self.reply = reply
        self.timeout = timeout
        self.outbox: dict[str, list[str]] = {}
        self.kv: dict[str, str] = {}

    async def rpush(self, key: str, val: str) -> None:
        self.outbox.setdefault(key, []).append(val)

    async def expire(self, key: str, ttl: int) -> None:
        return None

    async def lrem(self, key: str, count: int, val: str) -> int:
        cola = self.outbox.get(key, [])
        if val not in cola:
            return 0
        cola.remove(val)
        return 1

    async def blpop(self, key: str, timeout: int | None = None) -> tuple[str, str] | None:
        if self.timeout:
            return None
        return (key, json.dumps(self.reply or {}))

    async def set(self, key: str, val: str, ex: int | None = None) -> None:
        self.kv[key] = val

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def delete(self, key: str) -> int:
        return 1 if self.kv.pop(key, None) is not None else 0


@pytest.mark.asyncio
async def test_request_send_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRedis(reply={"ok": True, "wamid": "WA-123"})
    fake.kv["waweb:ready:t1"] = "1"
    monkeypatch.setattr(handoff, "_redis", lambda: fake)

    wamid = await handoff.request_send(
        tenant_id="t1", connection_id="c1", to="573001112233", text="hola"
    )
    assert wamid == "WA-123"

    job = json.loads(fake.outbox["waweb:outbox:t1"][0])
    assert job["to"] == "573001112233"
    assert job["text"] == "hola"
    assert job["kind"] == "text"
    assert job["connection_id"] == "c1"


@pytest.mark.asyncio
async def test_request_send_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRedis(timeout=True)
    fake.kv["waweb:ready:t1"] = "1"
    monkeypatch.setattr(handoff, "_redis", lambda: fake)
    monkeypatch.setattr(handoff, "REPLY_TIMEOUT_S", 0)
    with pytest.raises(handoff.WaWebError):
        await handoff.request_send(tenant_id="t1", connection_id=None, to="57300", text="x")
    assert fake.outbox["waweb:outbox:t1"] == [], "lo que el connector no tomó no puede salir después"


@pytest.mark.asyncio
async def test_la_espera_supera_el_corte_de_lectura_del_cliente_de_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nota de voz duplicada (test, 2026-12-22): el cliente corta a los 5 s y el envío tarda más."""
    fake = FakeRedis(reply={"ok": True, "wamid": "WA-LENTO"})
    fake.kv["waweb:ready:t1"] = "1"
    monkeypatch.setattr(handoff, "_redis", lambda: fake)
    esperas: list[int | None] = []
    responder = fake.blpop

    async def _blpop(key: str, timeout: int | None = None) -> tuple[str, str] | None:
        esperas.append(timeout)
        return await responder(key, timeout) if len(esperas) > 4 else None

    monkeypatch.setattr(fake, "blpop", _blpop)
    assert await handoff.request_send(tenant_id="t1", connection_id=None, to="57300", text="x") == "WA-LENTO"
    assert len(fake.outbox["waweb:outbox:t1"]) == 1
    assert all(t is not None and 0 < t < 5 for t in esperas)


@pytest.mark.asyncio
async def test_el_reintento_del_mismo_envio_no_sale_dos_veces(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.waweb import outbound as outbound_mod
    from core.waweb.policy import WaWebPolicy

    fake = FakeRedis(reply={"ok": True, "wamid": "WA-1"})
    fake.kv["waweb:ready:t1"] = "1"
    monkeypatch.setattr(handoff, "_redis", lambda: fake)
    enviados: list[str] = []

    class Backend:
        async def send_audio(self, *, to: str, audio_url: str, ptt: bool = True) -> str:
            enviados.append(audio_url)
            return "WA-1"

    async def _pedir(clave: str) -> str:
        ficha = handoff.clave_de_envio.set(clave)
        try:
            return await handoff.request_send(
                tenant_id="t1", connection_id="c1", to="57300", text="", audio_url="https://api/files/a.ogg"
            )
        finally:
            handoff.clave_de_envio.reset(ficha)

    async def _connector(job: dict[str, Any]) -> dict[str, Any]:
        politica = WaWebPolicy(send_min_delay_ms=0, send_max_delay_ms=0)
        await outbound_mod.process_job(job, Backend(), politica)  # type: ignore[arg-type]
        return json.loads(fake.outbox[handoff.reply_key(job["request_id"])][-1])

    await _pedir("m1")
    job = json.loads(fake.outbox["waweb:outbox:t1"].pop())
    assert await _connector(job) == {"ok": True, "wamid": "WA-1"}
    # El reintento ya estaba en cola cuando salió el primero: el connector no lo manda otra vez.
    assert await _connector(job) == {"ok": True, "wamid": "WA-1"}
    assert len(enviados) == 1
    # Un reintento posterior ni se encola, aunque la sesión se haya caído.
    del fake.kv["waweb:ready:t1"]
    assert await _pedir("m1") == "WA-1"
    assert fake.outbox["waweb:outbox:t1"] == []

    fake.kv["waweb:ready:t1"] = "1"
    await _pedir("m2")
    await _connector(json.loads(fake.outbox["waweb:outbox:t1"].pop()))
    assert len(enviados) == 2, "otro mensaje sí sale"


@pytest.mark.asyncio
async def test_request_send_sin_conexion_falla_rapido(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRedis(reply={"ok": True, "wamid": "X"})
    monkeypatch.setattr(handoff, "_redis", lambda: fake)
    with pytest.raises(handoff.WaWebError, match="no está conectado"):
        await handoff.request_send(tenant_id="t1", connection_id=None, to="57300", text="x")


@pytest.mark.asyncio
async def test_reset_signal_se_publica_y_se_consume(monkeypatch: pytest.MonkeyPatch) -> None:
    """El reset del panel debe poder consumirse una sola vez (dispara QR nuevo)."""
    fake = FakeRedis()
    monkeypatch.setattr(handoff, "_redis", lambda: fake)

    assert await handoff.consume_reset("t1") is False  # nada pendiente
    await handoff.request_reset("t1")
    assert fake.kv["waweb:reset:t1"] == "1"
    assert await handoff.consume_reset("t1") is True   # se consume
    assert await handoff.consume_reset("t1") is False  # ya no está


@pytest.mark.asyncio
async def test_request_send_error_del_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRedis(reply={"ok": False, "error": "sin sesión"})
    fake.kv["waweb:ready:t1"] = "1"
    monkeypatch.setattr(handoff, "_redis", lambda: fake)
    with pytest.raises(handoff.WaWebError, match="sin sesión"):
        await handoff.request_send(tenant_id="t1", connection_id=None, to="57300", text="x")


@pytest.mark.asyncio
async def test_request_send_policy_blocked_es_recuperable(monkeypatch: pytest.MonkeyPatch) -> None:
    """El rechazo por tope/pausa llega como `WaWebPolicyBlocked` (subclase de
    `WaWebError`) para que el worker lo reprograme en vez de escalar (ADR-0103)."""
    fake = FakeRedis(
        reply={"ok": False, "reason": "policy", "error": "envíos pausados o tope diario alcanzado"}
    )
    fake.kv["waweb:ready:t1"] = "1"
    monkeypatch.setattr(handoff, "_redis", lambda: fake)
    with pytest.raises(handoff.WaWebPolicyBlocked, match="tope diario"):
        await handoff.request_send(tenant_id="t1", connection_id=None, to="57300", text="x")
    assert issubclass(handoff.WaWebPolicyBlocked, handoff.WaWebError)


def test_qr_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRedis()
    monkeypatch.setattr(handoff, "_redis", lambda: fake)

    import asyncio

    asyncio.run(handoff.publish_qr("t1", "QR-DATA"))
    assert asyncio.run(handoff.read_qr("t1")) == "QR-DATA"
    assert asyncio.run(handoff.read_qr("otro")) is None
    asyncio.run(handoff.clear_qr("t1"))
    assert asyncio.run(handoff.read_qr("t1")) is None


@pytest.mark.asyncio
async def test_adapter_quita_prefijo_whatsapp(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRedis(reply={"ok": True, "wamid": "WA-9"})
    tenant = str(uuid.UUID(int=7))
    fake.kv[f"waweb:ready:{tenant}"] = "1"
    monkeypatch.setattr(handoff, "_redis", lambda: fake)
    monkeypatch.setattr(adapters, "get_current_tenant_id", lambda: uuid.UUID(int=7))

    adapter = adapters.WaWebOutbound()
    wamid = await adapter.send_text({"connection_id": "c1"}, "whatsapp:+573001112233", "hola")
    assert wamid == "WA-9"

    job = json.loads(fake.outbox[f"waweb:outbox:{tenant}"][0])
    assert job["to"] == "573001112233"


@pytest.mark.asyncio
async def test_el_adaptador_entrega_un_lid_con_su_servidor(monkeypatch: pytest.MonkeyPatch) -> None:
    """HU-CONN-34: `whatsapp:<id>@lid` sale al conector como `<id>@lid`, no como dígitos sueltos."""
    tenant = uuid.UUID(int=7)
    fake = FakeRedis(reply={"ok": True, "wamid": "WA-9"})
    fake.kv[f"waweb:ready:{tenant}"] = "1"
    monkeypatch.setattr(handoff, "_redis", lambda: fake)
    monkeypatch.setattr(adapters, "get_current_tenant_id", lambda: tenant)

    await adapters.WaWebOutbound().send_text({"connection_id": "c1"}, "whatsapp:988877766655544@lid", "hola")

    job = json.loads(fake.outbox[f"waweb:outbox:{tenant}"][0])
    assert job["to"] == "988877766655544@lid"


@pytest.mark.asyncio
async def test_request_send_audio_encola_kind_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRedis(reply={"ok": True, "wamid": "WA-AUDIO"})
    fake.kv["waweb:ready:t1"] = "1"
    monkeypatch.setattr(handoff, "_redis", lambda: fake)

    wamid = await handoff.request_send(
        tenant_id="t1",
        connection_id="c1",
        to="573001112233",
        text="",
        audio_url="https://api/files/audio.ogg",
    )

    assert wamid == "WA-AUDIO"
    job = json.loads(fake.outbox["waweb:outbox:t1"][0])
    assert job["kind"] == "audio"
    assert job["audio_url"] == "https://api/files/audio.ogg"
    assert job["text"] == ""


@pytest.mark.asyncio
async def test_process_job_audio_usa_send_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.waweb import outbound as outbound_mod
    from core.waweb.policy import WaWebPolicy

    fake = FakeRedis()
    monkeypatch.setattr(outbound_mod.handoff, "get_redis", lambda: fake)

    class Backend:
        enviado: tuple[str, str, bool] | None = None

        async def send(self, **_k: object) -> str:
            raise AssertionError("un audio no puede salir como texto")

        async def send_audio(self, *, to: str, audio_url: str, ptt: bool = True) -> str:
            self.enviado = (to, audio_url, ptt)
            return "WA-AUDIO"

    async def _sleep(_s: float) -> None:
        return None

    backend = Backend()
    await outbound_mod.process_job(
        {
            "request_id": "r1",
            "to": "573001112233",
            "kind": "audio",
            "audio_url": "https://api/files/audio.ogg",
        },
        backend,
        WaWebPolicy(send_min_delay_ms=0, send_max_delay_ms=0),
        sleep=_sleep,
    )

    assert backend.enviado == ("573001112233", "https://api/files/audio.ogg", True)
    respuesta = json.loads(fake.outbox["waweb:reply:r1"][0])
    assert respuesta == {"ok": True, "wamid": "WA-AUDIO"}


@pytest.mark.asyncio
async def test_process_job_imagen_usa_send_image(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.waweb import outbound as outbound_mod
    from core.waweb.policy import WaWebPolicy

    fake = FakeRedis()
    monkeypatch.setattr(outbound_mod.handoff, "get_redis", lambda: fake)

    class Backend:
        enviado: tuple[str, str, str] | None = None

        async def send(self, **_k: object) -> str:
            raise AssertionError("una imagen no puede salir como texto")

        async def send_image(self, *, to: str, image_url: str, caption: str = "") -> str:
            self.enviado = (to, image_url, caption)
            return "WA-IMAGE"

    async def _sleep(_s: float) -> None:
        return None

    backend = Backend()
    await outbound_mod.process_job(
        {
            "request_id": "r2",
            "to": "573001112233",
            "kind": "image",
            "image_url": "https://api/files/foto.jpg",
            "text": "mirá",
        },
        backend,
        WaWebPolicy(send_min_delay_ms=0, send_max_delay_ms=0),
        sleep=_sleep,
    )

    assert backend.enviado == ("573001112233", "https://api/files/foto.jpg", "mirá")
    assert json.loads(fake.outbox["waweb:reply:r2"][0]) == {"ok": True, "wamid": "WA-IMAGE"}
