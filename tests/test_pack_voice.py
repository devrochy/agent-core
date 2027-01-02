"""Reglas y síntesis del pack de voz (ADR-0197)."""

from __future__ import annotations

import uuid

import pytest
from pack_voice import module as voice_module
from pack_voice import montos, policy, tts
from pack_voice.config import VoiceConfig
from pack_voice.montos import montos_hablados

from core.mcp.host import MCPHost
from core.mcp.types import VoiceSynthesis
from core.media.errors import MediaProviderError
from core.media.tts import SpeechResult
from core.shared.tenant import tenant_scope


def _config(**overrides) -> VoiceConfig:  # type: ignore[no-untyped-def]
    base = {
        "respuesta": "texto_y_voz",
        "modo": "mixto",
        "solo_si_cliente_manda_audio": True,
        "probabilidad_voz": 100,
        "evitar_voz_seguida": True,
        "max_caracteres": 600,
    }
    base.update(overrides)
    return VoiceConfig(**base)


def test_solo_texto_no_usa_voz() -> None:
    assert not policy.decidir_por_reglas(
        _config(respuesta="solo_texto", modo="siempre"), texto="hola", es_audio_entrante=True, voz_anterior=False, azar=1
    )


@pytest.mark.parametrize(
    ("guardado", "respuesta", "modo"),
    [
        ({}, "texto_y_voz", "mixto"),
        ({"enabled": True, "modo": "siempre", "incluir_texto": True}, "texto_y_voz", "siempre"),
        ({"enabled": True, "modo": "siempre", "incluir_texto": False}, "voz", "siempre"),
        ({"enabled": True, "modo": "nunca", "incluir_texto": False}, "solo_texto", "mixto"),
        ({"enabled": False, "modo": "siempre", "incluir_texto": True}, "solo_texto", "siempre"),
    ],
)
def test_lee_lo_guardado_antes_de_las_tres_opciones(guardado: dict[str, object], respuesta: str, modo: str) -> None:
    config = VoiceConfig.model_validate(guardado)
    assert (config.respuesta, config.modo) == (respuesta, modo)


def test_el_formulario_ofrece_las_tres_opciones_en_espanol() -> None:
    schema = VoiceConfig.model_json_schema()
    campo = schema["properties"]["respuesta"]
    assert [campo["x-enumLabels"][v] for v in campo["enum"]] == ["Solo voz", "Texto y voz", "Solo texto"]
    assert not {"enabled", "incluir_texto"} & set(schema["properties"])


@pytest.mark.parametrize(
    ("respuesta", "texto", "con_texto"),
    [
        ("texto_y_voz", "Hola", True),
        ("voz", "El baño vale $38.000 y el corte $52.000, de 8 a 18.", False),
        ("voz", "Paga aquí: https://pagos.test/abc", True),
        ("voz", "Escribe a ventas@negocio.test", True),
        ("voz", "Consigna a la cuenta 123-456789-00", True),
        ("voz", "Llama al 300 123 4567", True),
    ],
)
async def test_solo_voz_escribe_lo_que_hay_que_copiar(
    monkeypatch: pytest.MonkeyPatch, respuesta: str, texto: str, con_texto: bool
) -> None:
    async def _cargar(**_: object) -> VoiceConfig:
        return _config(respuesta=respuesta)

    async def _estado(_conversation_id: uuid.UUID):
        return True, True, False

    monkeypatch.setattr(policy, "cargar_config", _cargar)
    monkeypatch.setattr(policy, "_estado_de_la_conversacion", _estado)
    plan = await policy.decidir(uuid.uuid4(), texto)
    assert plan is not None
    assert plan.include_text is con_texto


def test_solo_responde_con_voz_si_el_cliente_mando_audio() -> None:
    config = _config()
    assert not policy.decidir_por_reglas(
        config, texto="hola", es_audio_entrante=False, voz_anterior=False, azar=1
    )
    assert policy.decidir_por_reglas(
        config, texto="hola", es_audio_entrante=True, voz_anterior=False, azar=1
    )


def test_evita_dos_voces_seguidas() -> None:
    assert not policy.decidir_por_reglas(
        _config(), texto="hola", es_audio_entrante=True, voz_anterior=True, azar=1
    )


def test_respuesta_larga_sale_solo_en_texto() -> None:
    assert not policy.decidir_por_reglas(
        _config(max_caracteres=50),
        texto="x" * 51,
        es_audio_entrante=True,
        voz_anterior=False,
        azar=1,
    )


def test_probabilidad_del_modo_mixto() -> None:
    config = _config(probabilidad_voz=50)
    assert policy.decidir_por_reglas(
        config, texto="hola", es_audio_entrante=True, voz_anterior=False, azar=50
    )
    assert not policy.decidir_por_reglas(
        config, texto="hola", es_audio_entrante=True, voz_anterior=False, azar=51
    )


def test_modo_siempre_no_sortea() -> None:
    assert policy.decidir_por_reglas(
        _config(modo="siempre", probabilidad_voz=0),
        texto="hola",
        es_audio_entrante=True,
        voz_anterior=False,
        azar=100,
    )


async def test_decidir_lee_el_estado_y_aplica_las_reglas(monkeypatch: pytest.MonkeyPatch) -> None:
    voz = _config()

    async def _cargar(**_: object) -> VoiceConfig:
        return voz

    async def _estado(_conversation_id: uuid.UUID):
        return True, True, False

    monkeypatch.setattr(policy, "cargar_config", _cargar)
    monkeypatch.setattr(policy, "_estado_de_la_conversacion", _estado)

    plan = await policy.decidir(uuid.uuid4(), "hola")
    assert plan is not None
    assert plan.include_text is True


async def test_decidir_sin_conversacion_waweb_no_usa_voz(monkeypatch: pytest.MonkeyPatch) -> None:
    voz = _config()

    async def _cargar(**_: object) -> VoiceConfig:
        return voz

    async def _estado(_conversation_id: uuid.UUID):
        return None

    monkeypatch.setattr(policy, "cargar_config", _cargar)
    monkeypatch.setattr(policy, "_estado_de_la_conversacion", _estado)

    assert await policy.decidir(uuid.uuid4(), "hola") is None


async def test_sintetizar_guarda_ogg_y_devuelve_url(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()

    async def _cargar(**_: object) -> VoiceConfig:
        return config

    async def _audio(*_a, **_k) -> SpeechResult:
        return SpeechResult(contenido=b"OggSdatos")

    async def _slug() -> str:
        return "demo"

    def _guardar(*_a, **_k):
        from types import SimpleNamespace

        return SimpleNamespace(key="demo/media/salientes/voz.ogg")

    class _Settings:
        openai_api_key = "sk-test"
        tts_timeout_s = 60.0

    monkeypatch.setattr(tts, "cargar_config", _cargar)
    monkeypatch.setattr(tts, "get_settings", lambda: _Settings())
    monkeypatch.setattr(tts, "sintetizar_audio", _audio)
    monkeypatch.setattr(tts, "current_tenant_slug", _slug)
    monkeypatch.setattr(tts, "guardar", _guardar)
    monkeypatch.setattr(tts, "url", lambda key, ttl_s=0: f"https://api/files/{key}")

    sintesis = await tts.sintetizar(uuid.uuid4(), "hola")

    assert sintesis is not None
    assert sintesis.audio_key == "demo/media/salientes/voz.ogg"
    assert sintesis.mimetype == "audio/ogg"


@pytest.mark.parametrize(
    ("texto", "moneda", "dicho"),
    [
        # Las dos formas en que hoy sale un precio: la del modelo y la del sistema.
        ("Choriperro $15,000", "COP", "Choriperro 15 mil pesos"),
        ("Total: $36.000.", "COP", "Total: 36 mil pesos."),
        ("total $36,000, pagando", "COP", "total 36 mil pesos, pagando"),
        ("$1.850.500", "COP", "1 millón 850 mil 500 pesos"),
        ("$2.000.000", "COP", "2 millones de pesos"),
        ("$1.000 y $1", "COP", "mil pesos y 1 peso"),
        ("$1,5 millones", "COP", "1 millón 500 mil pesos"),
        ("$15 mil pesos", "COP", "15 mil pesos"),
        ("$15.000 COP", "COP", "15 mil pesos"),
        ("COP 15.000 o 15.000 COP", "COP", "15 mil pesos o 15 mil pesos"),
        ("$15,000", "MXN", "15 mil pesos"),
        ("$15.50", "USD", "15 dólares con 50 centavos"),
        ("12.50 USD", "USD", "12 dólares con 50 centavos"),
        ("S/ 20", "PEN", "20 soles"),
        ("$20", "PEN", "20 soles"),
        ("$20", "EUR", "20 EUR"),
        # El texto que nombra otra moneda manda sobre la del negocio.
        ("US$ 20 o $20 dólares", "COP", "20 dólares o 20 dólares"),
        ("Brisa 600 ml, Carrera 24 #65-30, OC-0001", "COP", "Brisa 600 ml, Carrera 24 #65-30, OC-0001"),
    ],
)
def test_los_montos_se_dicen_con_la_moneda(texto: str, moneda: str, dicho: str) -> None:
    assert montos_hablados(texto, moneda) == dicho


async def test_sintetizar_dice_la_moneda_del_negocio(monkeypatch: pytest.MonkeyPatch) -> None:
    enviados: list[str] = []

    async def _cargar(**_: object) -> VoiceConfig:
        return _config()

    async def _audio(texto: str, **_k) -> SpeechResult:
        enviados.append(texto)
        raise MediaProviderError("corta aquí", code="x")

    async def _moneda() -> str:
        return "PEN"

    monkeypatch.setattr(tts, "cargar_config", _cargar)
    monkeypatch.setattr(tts, "sintetizar_audio", _audio)
    monkeypatch.setattr(tts, "get_settings", lambda: type("S", (), {"openai_api_key": "sk-test"})())
    monkeypatch.setattr(montos, "moneda_del_negocio", _moneda)

    await tts.sintetizar(uuid.uuid4(), "Total: $39,000")
    assert enviados == ["Total: 39 mil soles"]


async def test_sin_poder_leer_la_moneda_se_dicen_pesos(monkeypatch: pytest.MonkeyPatch) -> None:
    def _sin_base() -> None:
        raise RuntimeError("sin base")

    monkeypatch.setattr(montos, "get_session", _sin_base)
    assert await montos.texto_para_voz("$39,000") == "39 mil pesos"


async def test_sintetizar_sin_llave_no_llama_a_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()

    async def _cargar(**_: object) -> VoiceConfig:
        return config

    async def _audio(*_a, **_k) -> SpeechResult:
        raise AssertionError("no debe llamar sin llave")

    monkeypatch.setattr(tts, "cargar_config", _cargar)
    monkeypatch.setattr(tts, "sintetizar_audio", _audio)
    monkeypatch.setattr(tts, "get_settings", lambda: type("S", (), {"openai_api_key": ""})())

    assert await tts.sintetizar(uuid.uuid4(), "hola") is None


async def test_module_registra_y_retira_los_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    host = MCPHost()

    async def _poli(_cid: uuid.UUID, _texto: str) -> bool:
        return True

    async def _synth(_cid: uuid.UUID, _texto: str) -> VoiceSynthesis:
        return VoiceSynthesis(audio_key="k", audio_url="https://api/files/k.ogg")

    monkeypatch.setattr(voice_module, "decidir", _poli)
    monkeypatch.setattr(voice_module, "sintetizar", _synth)
    host.begin_activation("pack_voice")
    voice_module.VoiceModule().on_activate(host)
    host.end_activation()

    con_voz, sin_voz = uuid.uuid4(), uuid.uuid4()

    async def _instaladas(_tid: uuid.UUID, agent_id: uuid.UUID) -> list[str]:
        return ["pack_voice"] if agent_id == con_voz else ["pack_commerce"]

    monkeypatch.setattr("core.agents.instalaciones_agente.instaladas_en_agente", _instaladas)
    async with tenant_scope(uuid.uuid4()):
        plan = await host.resolve_voice(uuid.uuid4(), "hola", agent_id=con_voz)
        assert await host.resolve_voice(uuid.uuid4(), "hola", agent_id=sin_voz) is None
        assert await host.resolve_voice(uuid.uuid4(), "hola", agent_id=None) is None
    assert plan is not None and plan.plugin_id == "pack_voice"
    sintesis = await host.synthesize_voice(uuid.uuid4(), "hola")
    assert sintesis is not None and sintesis.audio_key == "k"

    host.remove_plugin("pack_voice")
    assert await host.resolve_voice(uuid.uuid4(), "hola", agent_id=con_voz) is None
    assert await host.synthesize_voice(uuid.uuid4(), "hola") is None
