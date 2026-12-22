"""ADR-0234 · notas de voz del chat web de punta a punta contra Postgres y Redis reales, con el STT simulado.

- Entrada: la ruta pública convierte y encola; el consumer transcribe y guarda la nota con su transcripción.
- Salida: la fila `audio/tts` se entrega solo al visitante de esa conversación; si no se pudo crear, llega el texto.
- Barreras: origen, Turnstile, tamaño, formato, cupo, negocio sin transcripción.
- Política: en este canal la voz solo contesta a un audio, aunque el agente esté en «siempre».
"""

from __future__ import annotations

import os
import subprocess
import uuid
from typing import Any

import pytest
from _api_helpers import uniq
from _ayudas_sql import _sql
from agentcore_channel_web.adapters import WebOutbound
from test_byok_produccion import _negocio
from test_chat_web_conexion import ORIGEN, SITE_KEY, _guardar, _publico, _webchat

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


@pytest.fixture(scope="module")
def grabacion() -> bytes:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", "-c:a", "libopus", "-f", "webm", "pipe:1"],
        capture_output=True, check=True, timeout=30,
    ).stdout


@pytest.fixture(autouse=True)
def _audio(monkeypatch, tmp_path) -> None:
    """Transcripción y archivos sin salir de la prueba."""
    from core.gateway import chat_web_audio
    from core.media import ingesta
    from core.media.config import AudioConfig
    from core.media.stt import TranscriptionResult

    config = AudioConfig(True, "openai", "gpt-4o-mini-transcribe", "sk-prueba", "platform")
    monkeypatch.setattr(chat_web_audio, "resolve_audio_config", lambda _s: config)
    monkeypatch.setattr(ingesta, "resolve_audio_config", lambda _s: config)
    monkeypatch.setenv("TENANTS_ROOT", str(tmp_path))

    async def _transcribir(*_a: Any, **_k: Any) -> TranscriptionResult:
        return TranscriptionResult("quiero una cita", 2.0, 0.001, "openai", "gpt-4o-mini-transcribe")

    monkeypatch.setattr(ingesta, "transcribir_audio", _transcribir)
    # El conftest pone un adaptador falso sin voz: aquí se prueba el del canal.
    monkeypatch.setattr("core.tasks.outbound_send.outbound_adapter_for", lambda *_a, **_k: WebOutbound())


def _visitante() -> str:
    return uniq("vis") + uuid.uuid4().hex


def _cabeceras(visitante: str, **otras: str) -> dict[str, str]:
    return {"Origin": ORIGEN, "X-Visitor-Id": visitante, "Content-Type": "audio/webm"} | otras


async def _enviar(app_client, key: str, visitante: str, datos: bytes, **otras: str):
    return await app_client.post(_publico(key, "audio"), headers=_cabeceras(visitante, **otras), content=datos)


async def _campos(external_id: str) -> dict[str, str]:
    from core.gateway.webhooks import INBOUND_STREAM
    from core.memory.working import get_redis

    entradas = await get_redis().xrevrange(INBOUND_STREAM, count=50)
    (campos,) = [f for _, f in entradas if f.get("external_message_id") == external_id]
    return campos


async def _entrante(app_client, monkeypatch, tid: uuid.UUID, key: str, visitante: str, datos: bytes) -> uuid.UUID:
    """Manda la nota y la procesa con el consumer; devuelve la conversación. El turno del agente no corre."""
    from core.orchestrator import consumer

    async def _nada(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(consumer, "enqueue_message", _nada, raising=False)
    r = await _enviar(app_client, key, visitante, datos)
    assert r.status_code == 200, r.text
    await consumer.handle_inbound(await _campos(r.json()["message_id"]))
    ((conversacion,),) = await _sql(
        tid,
        "select c.id from conversations c join customers cu on cu.id = c.customer_id "
        "where c.tenant_id = :t and cu.external_id = :e",
        t=tid, e=f"web:{visitante}",
    )
    return conversacion


async def _salida(tid: uuid.UUID, conversacion: uuid.UUID, texto: str, turno: uuid.UUID | None = None) -> uuid.UUID:
    fila = uuid.uuid4()
    await _sql(
        tid,
        "insert into messages (id, tenant_id, conversation_id, direction, sender_type, content, media_type, "
        "media_transcription, status, turn_id) values (:id, :t, :c, 'outbound', 'agent', '', 'audio/tts', :x, 'queued', :u)",
        id=fila, t=tid, c=conversacion, x=texto, u=turno,
    )
    return fila


async def _items(app_client, key: str, visitante: str) -> list[dict[str, Any]]:
    r = await app_client.get(_publico(key, "messages"), headers=_cabeceras(visitante))
    assert r.status_code == 200, r.text
    return r.json()["items"]


async def test_la_nota_del_visitante_se_transcribe_y_solo_la_escucha_quien_la_mando(
    app_client, monkeypatch, grabacion
) -> None:
    tid = await _negocio()
    key = (await _guardar(app_client, tid))["key"]
    config = (await app_client.get(_publico(key, "config"))).json()
    assert config["audio"] is True and config["audio_max_segundos"] == 60

    visitante = _visitante()
    await _entrante(app_client, monkeypatch, tid, key, visitante, grabacion)
    (item,) = await _items(app_client, key, visitante)
    assert (item["direction"], item["audio"], item["transcripcion"]) == ("inbound", "listo", "quiero una cita")

    ruta = _publico(key, f"audio/{item['id']}")
    r = await app_client.get(ruta, headers=_cabeceras(visitante))
    assert r.status_code == 200 and r.headers["content-type"] == "audio/ogg" and r.content.startswith(b"OggS")

    # Otro visitante con su propia conversación, uno sin conversación, y otro negocio.
    ajeno = _visitante()
    await _entrante(app_client, monkeypatch, tid, key, ajeno, grabacion)
    otra_key = (await _guardar(app_client, await _negocio()))["key"]
    for clave, quien in ((key, ajeno), (key, _visitante()), (otra_key, visitante)):
        r = await app_client.get(_publico(clave, f"audio/{item['id']}"), headers=_cabeceras(quien))
        assert r.status_code == 404 and r.json()["error"] == "no_audio"
    r = await app_client.get(ruta, headers=_cabeceras(visitante, Origin="https://otro.example"))
    assert r.status_code == 403


async def test_la_respuesta_en_voz_sale_por_el_worker_y_se_escucha(app_client, monkeypatch, grabacion) -> None:
    from core.almacenamiento import guardar, url
    from core.gateway import chat_web_audio
    from core.mcp.host import mcp_host
    from core.mcp.types import VoiceSynthesis
    from core.shared.tenant import current_tenant_slug
    from core.tasks import outbound_send

    tid = await _negocio()
    key = (await _guardar(app_client, tid))["key"]
    visitante = _visitante()
    conversacion = await _entrante(app_client, monkeypatch, tid, key, visitante, grabacion)
    fila = await _salida(tid, conversacion, "Claro, ¿para qué día?")

    item = (await _items(app_client, key, visitante))[-1]
    assert (item["id"], item["audio"], item["content"]) == (str(fila), "pendiente", "")
    ruta = _publico(key, f"audio/{fila}")
    assert (await app_client.get(ruta, headers=_cabeceras(visitante))).status_code == 202

    ogg = await chat_web_audio.normalizar(grabacion)

    async def _sintetizar(*_a: Any, **_k: Any) -> VoiceSynthesis:
        ref = guardar(
            "media", ogg, mimetype="audio/ogg", tenant_slug=await current_tenant_slug(), subcarpeta="salientes",
        )
        # Firma ya vencida: quien autoriza es la conversación, no la URL.
        return VoiceSynthesis(audio_key=ref.key, audio_url=url(ref.key, ttl_s=-10), mimetype="audio/ogg")

    monkeypatch.setattr(mcp_host, "synthesize_voice", _sintetizar)
    assert await outbound_send._send_one(fila, tid) is None
    r = await app_client.get(ruta, headers=_cabeceras(visitante))
    assert r.status_code == 200 and r.content == ogg


async def test_si_la_voz_falla_llega_el_texto_una_sola_vez(app_client, monkeypatch, grabacion) -> None:
    from core.mcp.host import mcp_host
    from core.tasks import outbound_send

    tid = await _negocio()
    key = (await _guardar(app_client, tid))["key"]
    visitante = _visitante()
    conversacion = await _entrante(app_client, monkeypatch, tid, key, visitante, grabacion)

    async def _sin_voz(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(mcp_host, "synthesize_voice", _sin_voz)
    for escrito, esperado in ((None, "Claro. ¿Para qué día?"), ("Claro.", None)):
        turno = uuid.uuid4()
        await _sql(
            tid,
            "insert into core_decisions (id, tenant_id, conversation_id, outcome, latency_ms) values (:id, :t, :c, 'routed', 1)",
            id=turno, t=tid, c=conversacion,
        )
        fila = await _salida(tid, conversacion, "Claro. ¿Para qué día?", turno)
        if escrito:
            await _sql(
                tid,
                "insert into messages (id, tenant_id, conversation_id, direction, sender_type, content, status, turn_id) "
                "values (:id, :t, :c, 'outbound', 'agent', :x, 'sent', :u)",
                id=uuid.uuid4(), t=tid, c=conversacion, x=escrito, u=turno,
            )
        assert await outbound_send._send_one(fila, tid) is None
        r = await app_client.get(_publico(key, f"audio/{fila}"), headers=_cabeceras(visitante))
        assert r.status_code == 404 and r.json()["texto"] == esperado


async def test_barreras_de_la_entrada(app_client, monkeypatch, grabacion) -> None:
    import core.api.routers.web_chat as web_chat
    from core.gateway import chat_web_audio

    tid = await _negocio()
    key = (await _guardar(app_client, tid))["key"]
    quien = _visitante()
    assert (await _enviar(app_client, key, quien, grabacion, Origin="https://otro.example")).status_code == 403
    assert (await _enviar(app_client, key, "corto", grabacion)).status_code == 422
    r = await _enviar(app_client, key, quien, b"no soy un audio")
    assert (r.status_code, r.json()["error"]) == (422, "invalid_audio")
    r = await _enviar(app_client, key, quien, b"\x1aE\xdf\xa3" + b"\x00" * chat_web_audio.MAX_BYTES)
    assert (r.status_code, r.json()["error"]) == (413, "audio_too_large")

    # Turnstile falla cerrado y no gasta el cupo.
    protegido = (await _guardar(app_client, await _negocio(), turnstile_site_key=SITE_KEY, turnstile_secret="s"))["key"]

    async def _verificar(token: str, _secret: str, _ip: str | None) -> bool:
        return token == "bueno"

    monkeypatch.setattr(web_chat, "_verify_turnstile", _verificar)
    assert (await _enviar(app_client, protegido, quien, grabacion)).status_code == 403
    r = await _enviar(app_client, protegido, quien, grabacion, **{"X-Turnstile-Token": "bueno"})
    assert r.status_code == 200, r.text

    # Cupo por visitante: el que se pasa queda fuera, otro sigue.
    monkeypatch.setattr(chat_web_audio, "_VISITANTE_LIMITE", 1)
    nuevo = _visitante()
    assert (await _enviar(app_client, key, nuevo, grabacion)).status_code == 200
    assert (await _enviar(app_client, key, nuevo, grabacion)).status_code == 429
    assert (await _enviar(app_client, key, _visitante(), grabacion)).status_code == 200

    from core.billing.enforcement import QuotaExceeded

    async def _agotado(*_a: Any, **_k: Any) -> None:
        raise QuotaExceeded("creditos", 10, 10)

    with monkeypatch.context() as sin_saldo:
        sin_saldo.setattr(chat_web_audio, "alcanza", _agotado)
        r = await _enviar(app_client, key, _visitante(), grabacion)
        assert (r.status_code, r.json()["error"]) == (409, "audio_unavailable")

    async def _no() -> bool:
        return False

    monkeypatch.setattr(chat_web_audio, "disponible", _no)
    r = await _enviar(app_client, key, quien, grabacion)
    assert (r.status_code, r.json()["error"]) == (409, "audio_unavailable")
    assert (await app_client.get(_publico(key, "config"))).json()["audio"] is False


async def test_la_voz_solo_contesta_a_un_audio(app_client, monkeypatch, grabacion) -> None:
    from pack_voice import policy
    from pack_voice.config import VoiceConfig

    from core.shared.tenant import tenant_scope

    async def _siempre() -> VoiceConfig:
        return VoiceConfig(enabled=True, modo="siempre")

    monkeypatch.setattr(policy, "cargar_config", _siempre)
    tid = await _negocio()
    key = (await _guardar(app_client, tid))["key"]
    conversacion = await _entrante(app_client, monkeypatch, tid, key, _visitante(), grabacion)
    (conexion,) = await _webchat(tid)
    async with tenant_scope(tid):
        assert await policy.decidir(conversacion, "Claro, te ayudo con eso.") is not None
    # Contestado el audio, el visitante escribe: la siguiente respuesta es texto.
    for direccion, quien, texto in (("outbound", "agent", "Listo"), ("inbound", "customer", "gracias")):
        await _sql(
            tid,
            "insert into messages (id, tenant_id, conversation_id, direction, sender_type, content) "
            "values (:id, :t, :c, :d, :s, :x)",
            id=uuid.uuid4(), t=tid, c=conversacion, d=direccion, s=quien, x=texto,
        )
    async with tenant_scope(tid):
        assert await policy.decidir(conversacion, "Con gusto, aquí estoy.") is None
    assert conexion.active is True
