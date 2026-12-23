"""Notas de voz que llegan en pausa, contra Postgres y Redis reales (ADR-0151, enmienda 2026-12-22).

- En pausa el audio se guarda sin transcribir y sin turno.
- Al reanudar se transcribe una sola vez y el agente lo lee, con la memoria de trabajo viva o vencida.
- Lo que ya contestó una persona no se transcribe.
- Aislamiento: otro negocio no transcribe ni lee el audio ajeno.
"""

from __future__ import annotations

import base64
import json
import os
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from _api_helpers import uniq
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

OGG = b"OggS" + b"\x00" * 64
AJUSTES = SimpleNamespace(language="es", audio_enabled=True)


@pytest.fixture(scope="module")
async def negocios() -> AsyncIterator[tuple[uuid.UUID, uuid.UUID]]:
    from _habilidades import onboard_tenant

    from core.shared.tenant import tenant_scope
    from core.tenants import deactivate_tenant, purge_tenant

    creados: list[tuple[uuid.UUID, str]] = []
    for prefijo in ("pausa-a", "pausa-b"):
        slug = f"{prefijo}-{uuid.uuid4().hex[:8]}"
        tid, _ = await onboard_tenant(name=f"Pausa {slug}", slug=slug, packs=[], sembrar_ejemplos=False)
        creados.append((tid, slug))
    yield creados[0][0], creados[1][0]
    for tid, slug in creados:
        async with tenant_scope(tid):
            await deactivate_tenant(str(tid))
        await purge_tenant(str(tid), f"ELIMINAR {slug}")


@pytest.fixture
def stt(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """STT de mentira: cuenta las llamadas pagadas y devuelve `texto`."""
    from core.media import ingesta
    from core.media.config import AudioConfig
    from core.media.stt import TranscriptionResult

    estado: dict[str, Any] = {"llamadas": 0, "texto": "quiero un corte"}

    async def _transcribir(*_a: Any, **_k: Any) -> TranscriptionResult:
        estado["llamadas"] += 1
        return TranscriptionResult(estado["texto"], 2.0, 0.001, "openai", "gpt-4o-mini-transcribe")

    monkeypatch.setattr(ingesta, "transcribir_audio", _transcribir)
    monkeypatch.setattr(
        ingesta, "resolve_audio_config",
        lambda _s: AudioConfig(True, "openai", "gpt-4o-mini-transcribe", "k", "platform"),
    )
    return estado


async def _sql(tid: uuid.UUID, sql: str, **params: Any) -> list[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            r = await session.execute(text(sql), params)
            return list(r.all()) if getattr(r, "returns_rows", False) else []


async def _audio_en_pausa(tid: uuid.UUID, cliente: str, monkeypatch: pytest.MonkeyPatch) -> uuid.UUID:
    """Pausa el negocio, recibe una nota de voz de WhatsApp Web, borra el original y reanuda."""
    from core.memory.working import get_redis
    from core.orchestrator import consumer
    from core.shared.tenant import tenant_scope

    async def _sin_turno(*_a: Any, **_k: Any) -> None:
        raise AssertionError("en pausa no corre el turno")

    monkeypatch.setattr("core.orchestrator.consumer.process_conversation", _sin_turno)
    monkeypatch.setattr("core.orchestrator.consumer.schedule_debounce", _sin_turno)
    wamid = uniq("wamid")
    clave = f"waweb:media:{tid}:{wamid}:0"
    await get_redis().set(clave, base64.b64encode(OGG).decode(), ex=60)
    await _sql(tid, "update app_settings set bot_paused = true where tenant_id = :t", t=tid)
    async with tenant_scope(tid):
        await consumer._handle_inbound_scoped({
            "tenant_id": str(tid), "provider": "waweb", "channel": "whatsapp", "external_message_id": wamid,
            "customer_external_id": cliente, "customer_name": "Ana", "content": "",
            "connection_external_id": "sin-conexion", "media_context": "",
            "media": json.dumps([{"type": "audio/ogg", "redis_key": clave}]),
        })
    await get_redis().delete(clave)  # al reanudar, el original ya venció
    await _sql(tid, "update app_settings set bot_paused = false where tenant_id = :t", t=tid)
    [(conv,)] = await _sql(
        tid, "select conversation_id from messages where tenant_id = :t and idempotency_key = :k", t=tid, k=wamid
    )
    return conv


async def _fila(tid: uuid.UUID, conv: uuid.UUID) -> Any:
    [fila] = await _sql(
        tid,
        "select content, media_type, media_url, media_transcription from messages "
        "where tenant_id = :t and conversation_id = :c and direction = 'inbound'",
        t=tid, c=conv,
    )
    return fila


async def _completar(tid: uuid.UUID, conv: uuid.UUID, mensaje: str) -> str:
    from core.media.pendientes import completar_audios
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await completar_audios(conv, AJUSTES, mensaje)


async def _historial(tid: uuid.UUID, conv: uuid.UUID) -> list[str]:
    from core.orchestrator.loop import _load_history
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return [m.content for m in await _load_history(conv)]


async def test_memoria_vencida_el_audio_se_lee_desde_la_base(negocios, stt, monkeypatch) -> None:
    tid, _ = negocios
    conv = await _audio_en_pausa(tid, uniq("cli"), monkeypatch)
    fila = await _fila(tid, conv)
    assert fila.content == "[Nota de voz]" and fila.media_url and fila.media_transcription is None
    assert stt["llamadas"] == 0, "en pausa no se paga"

    assert await _completar(tid, conv, "¿me ayudas?") == "¿me ayudas?"
    assert await _historial(tid, conv) == ["[Nota de voz] quiero un corte"]
    await _completar(tid, conv, "¿sigues ahí?")
    assert stt["llamadas"] == 1, "se paga una sola vez"
    [(cobros,)] = await _sql(
        tid, "select count(*) from usage_ledger where tenant_id = :t and conversation_id = :c and kind = 'stt'",
        t=tid, c=conv,
    )
    assert cobros == 1


async def test_memoria_viva_el_audio_entra_una_vez(negocios, stt, monkeypatch) -> None:
    from core.memory import working
    from core.shared.tenant import tenant_scope

    tid, _ = negocios
    conv = await _audio_en_pausa(tid, uniq("cli"), monkeypatch)
    async with tenant_scope(tid):
        await working.append_turn(conv, "user", "hola")
        await working.append_turn(conv, "assistant", "¡Hola!")
    await _completar(tid, conv, "¿me ayudas?")
    await _completar(tid, conv, "¿me ayudas?")
    assert await _historial(tid, conv) == ["hola", "¡Hola!", "[Nota de voz] quiero un corte"]


async def test_si_el_turno_es_ese_audio_se_usa_su_texto(negocios, stt, monkeypatch) -> None:
    tid, _ = negocios
    conv = await _audio_en_pausa(tid, uniq("cli"), monkeypatch)
    assert await _completar(tid, conv, "[Nota de voz]") == "[Nota de voz] quiero un corte"


async def test_audio_ilegible_no_se_vuelve_a_pagar(negocios, stt, monkeypatch) -> None:
    tid, _ = negocios
    stt["texto"] = ""
    conv = await _audio_en_pausa(tid, uniq("cli"), monkeypatch)
    for _ in range(2):
        assert await _completar(tid, conv, "hola") == "hola"
    assert stt["llamadas"] == 1
    assert await _historial(tid, conv) == ["[Nota de voz]"]


async def test_lo_que_contesto_una_persona_no_se_transcribe(negocios, stt, monkeypatch) -> None:
    tid, _ = negocios
    conv = await _audio_en_pausa(tid, uniq("cli"), monkeypatch)
    await _sql(
        tid,
        "insert into messages (id, tenant_id, conversation_id, direction, sender_type, content, status, created_at) "
        "values (gen_random_uuid(), :t, :c, 'outbound', 'human', 'Ya te atiendo', 'sent', now())",
        t=tid, c=conv,
    )
    await _completar(tid, conv, "gracias")
    assert stt["llamadas"] == 0


async def test_otro_negocio_no_toca_el_audio(negocios, stt, monkeypatch) -> None:
    tid, ajeno = negocios
    conv = await _audio_en_pausa(tid, uniq("cli"), monkeypatch)
    assert await _completar(ajeno, conv, "hola") == "hola"
    assert stt["llamadas"] == 0
    assert (await _fila(tid, conv)).media_transcription is None


async def test_un_archivo_de_otro_negocio_no_se_lee(negocios, stt, monkeypatch) -> None:
    tid, ajeno = negocios
    conv = await _audio_en_pausa(tid, uniq("cli"), monkeypatch)
    conv_ajena = await _audio_en_pausa(ajeno, uniq("cli"), monkeypatch)
    de_a = (await _fila(tid, conv)).media_url
    await _sql(
        ajeno, "update messages set media_url = :u where tenant_id = :t and conversation_id = :c",
        u=de_a, t=ajeno, c=conv_ajena,
    )
    await _completar(ajeno, conv_ajena, "hola")
    assert stt["llamadas"] == 0
    assert (await _fila(ajeno, conv_ajena)).media_transcription is None


async def test_dos_turnos_a_la_vez_pagan_una_vez(negocios, stt, monkeypatch) -> None:
    import asyncio

    tid, _ = negocios
    conv = await _audio_en_pausa(tid, uniq("cli"), monkeypatch)
    await asyncio.gather(_completar(tid, conv, "hola"), _completar(tid, conv, "hola"))
    assert stt["llamadas"] == 1


async def test_un_audio_que_falla_no_pierde_los_demas(negocios, stt, monkeypatch) -> None:
    from core.media import pendientes

    tid, _ = negocios
    cliente = uniq("cli")
    conv = await _audio_en_pausa(tid, cliente, monkeypatch)
    assert await _audio_en_pausa(tid, cliente, monkeypatch) == conv
    original, vistos = pendientes._transcribir, []

    async def _uno_falla(*args: Any) -> str | None:
        vistos.append(1)
        if len(vistos) == 1:
            raise OSError("disco")
        return await original(*args)

    monkeypatch.setattr(pendientes, "_transcribir", _uno_falla)
    await _completar(tid, conv, "hola")
    filas = await _sql(
        tid, "select media_transcription from messages where tenant_id = :t and conversation_id = :c", t=tid, c=conv
    )
    assert sorted(str(f[0]) for f in filas) == ["None", "quiero un corte"]
