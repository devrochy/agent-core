"""Notas de voz del chat web (ADR-0234): conversión con ffmpeg real, cupos y texto de respaldo. Sin red ni BD."""

from __future__ import annotations

import asyncio
import subprocess
import uuid

import pytest

from core.gateway import chat_web_audio as cwa
from core.media.duracion import duracion_ogg_opus

pytestmark = pytest.mark.asyncio


def _grabacion(*salida: str, segundos: float = 2) -> bytes:
    """Lo que entrega un navegador: `salida` son las opciones de códec y contenedor de ffmpeg."""
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=duration={segundos}", *salida, "pipe:1"],
        capture_output=True, check=True, timeout=30,
    ).stdout


CHROME = ("-c:a", "libopus", "-f", "webm")
FIREFOX = ("-c:a", "libopus", "-f", "ogg")
SAFARI = ("-c:a", "aac", "-movflags", "frag_keyframe+empty_moov", "-f", "mp4")


@pytest.mark.parametrize("formato", [CHROME, FIREFOX, SAFARI], ids=["chrome", "firefox", "safari"])
async def test_la_grabacion_de_cada_navegador_queda_en_ogg_con_duracion(formato: tuple[str, ...]) -> None:
    ogg = await cwa.normalizar(_grabacion(*formato))
    assert ogg.startswith(b"OggS")
    assert duracion_ogg_opus(ogg) == pytest.approx(2, abs=0.2)


async def test_una_grabacion_larga_se_corta_en_el_maximo() -> None:
    ogg = await cwa.normalizar(_grabacion(*CHROME, segundos=cwa.MAX_SEGUNDOS + 30))
    assert duracion_ogg_opus(ogg) == pytest.approx(cwa.MAX_SEGUNDOS, abs=0.5)


async def test_marcas_de_tiempo_falsas_no_alargan_la_grabacion() -> None:
    falso = _grabacion("-c:a", "libopus", "-bsf:a", "setts=ts=N/100", "-f", "webm", segundos=cwa.MAX_SEGUNDOS + 60)
    assert duracion_ogg_opus(await cwa.normalizar(falso)) <= cwa.MAX_SEGUNDOS + 1


@pytest.mark.parametrize(
    "datos",
    [
        b"",
        b"#EXTM3U\nhttp://169.254.169.254/latest\n",  # lista de reproducción: ffmpeg abriría la dirección
        b"<svg xmlns='http://www.w3.org/2000/svg'/>",
        b"\x1aE\xdf\xa3" + b"\x00" * 200,  # la firma de WebM sin nada adentro
        b"OggS" + b"\x00" * 200,
    ],
    ids=["vacio", "lista", "svg", "webm-roto", "ogg-roto"],
)
async def test_lo_que_no_es_una_grabacion_se_rechaza(datos: bytes) -> None:
    with pytest.raises(cwa.AudioInvalido):
        await cwa.normalizar(datos)


async def test_un_toque_sin_querer_se_rechaza() -> None:
    with pytest.raises(cwa.AudioInvalido):
        await cwa.normalizar(_grabacion(*CHROME, segundos=0.1))


async def test_sin_turno_para_convertir_avisa_y_no_se_queda_esperando(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cwa, "_conversiones", asyncio.Semaphore(0))
    monkeypatch.setattr(cwa, "_ESPERA_TURNO_S", 0.01)
    with pytest.raises(cwa.AudioOcupado):
        await cwa.normalizar(_grabacion(*CHROME, segundos=1))


async def test_un_visitante_cortado_no_gasta_el_cupo_del_widget(monkeypatch: pytest.MonkeyPatch) -> None:
    vistos: list[tuple[str, bool]] = []

    async def _hit(bucket, *, name, fail_closed=False, **_k):  # type: ignore[no-untyped-def]
        vistos.append((bucket.key, fail_closed))
        return "audio_visitante" in bucket.key

    monkeypatch.setattr(cwa.rate_limit, "hit", _hit)
    assert await cwa.excede_cupo("clave", "huella") is True
    assert vistos == [("rl:web_chat:audio_visitante:clave:huella", True)], "y sin Redis no se transcribe"


def _mensaje(**campos):  # type: ignore[no-untyped-def]
    from core.db.models import Message

    base = {"id": uuid.uuid4(), "direction": "outbound", "status": "sent", "content": ""}
    return Message(**(base | campos))


@pytest.mark.parametrize(
    ("campos", "esperado"),
    [
        ({"media_type": "audio/tts", "status": "queued"}, "pendiente"),
        ({"media_type": "audio/tts", "status": "failed"}, None),
        ({"media_type": "audio/ogg", "media_url": "acme/media/salientes/a.ogg"}, "listo"),
        ({"media_type": "audio/ogg"}, None),
        ({"media_type": "image/png", "media_url": "https://x/y.png"}, None),
        ({}, None),
    ],
)
async def test_estado_del_audio(campos: dict[str, str], esperado: str | None) -> None:
    assert cwa.estado(_mensaje(**campos)) == esperado
