"""Canal de chat web embebible (HU-CHAN-02).

Tests puros: registry, adaptador de salida, validación de Origin y rate limit.
El comportamiento de los endpoints (Turnstile, rate limit, tenant por clave)
vive en `core/api/routers/web_chat.py` y se prueba ahí sin tocar red/BD.

El rate limit es por (widget, IP) en Redis: una IP que escribe a un widget no
consume el cupo de otro tenant. Además, las keys inexistentes cuentan por IP y,
con ese cupo lleno, la IP recibe 429 antes de tocar la base. La mecánica de la
ventana (purga, TTL, tope del set, fail-open) se prueba en `test_rate_limit.py`;
aquí, cómo arma el widget sus cupos. Redis es el doble de `conftest.py`.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from starlette.requests import Request

from core.api.routers import web_chat
from core.api.routers.web_chat import origin_allowed
from core.gateway.channels.registry import outbound_adapter_for, providers

KEY_A = "widgetKeyTenantA_0123456789abcdef"
VISITANTE = "0123456789abcdef0123456789abcdef"  # 32 hex, como el de `crypto.randomUUID()` del widget
KEY_B = "widgetKeyTenantB_0123456789abcdef"


def test_registry_incluye_el_canal_web():
    assert "web" in providers()


def test_registry_resuelve_el_adaptador_web():
    adapter = outbound_adapter_for("web")
    assert adapter.provider == "web"


def test_web_outbound_devuelve_id_sintetico():
    from agentcore_channel_web.adapters import WebOutbound

    wamid = asyncio.run(WebOutbound().send_text({}, "web:visitor-1", "hola"))
    otro = asyncio.run(WebOutbound().send_text({}, "web:visitor-1", "chao"))
    # Único por mensaje (índice único por tenant y `external_message_id`), sin el visitante.
    assert wamid.startswith("web:") and otro.startswith("web:") and wamid != otro
    assert "visitor" not in wamid


def test_web_outbound_acepta_interactivo():
    """C3: el mensaje ya está persistido con sus botones; el adaptador solo devuelve un id único."""
    from agentcore_channel_web.adapters import WebOutbound

    adapter = WebOutbound()
    interactivo = {"type": "button", "body": "¿Aceptas?", "buttons": [{"id": "opt:a", "title": "Sí"}]}
    wamid = asyncio.run(adapter.send_interactive({}, "web:visitor-1", interactivo))
    otro = asyncio.run(adapter.send_interactive({}, "web:visitor-1", interactivo))
    assert wamid.startswith("web:") and otro.startswith("web:") and wamid != otro
    assert "visitor" not in wamid


def test_origin_exacto_permitido():
    allowed = ["https://negocio.com", "https://www.negocio.com"]
    assert origin_allowed("https://negocio.com", allowed)
    assert origin_allowed("https://www.negocio.com", allowed)
    # Barra final y mayúsculas no cambian la comparación.
    assert origin_allowed("https://NEGOCIO.com/", allowed)


def test_origin_no_permitido():
    allowed = ["https://negocio.com"]
    assert not origin_allowed("", allowed)
    assert not origin_allowed("https://otro.com", allowed)
    assert not origin_allowed("http://negocio.com", allowed)  # esquema distinto
    assert not origin_allowed("https://evil.com.negocio.com", allowed)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch, rl_redis):
    monkeypatch.setattr(web_chat, "_RATE_LIMIT", 3)
    monkeypatch.setattr(web_chat, "_MISS_LIMIT", 2)
    return rl_redis


async def test_rate_limit_corta_tras_el_tope(redis) -> None:
    ip = "203.0.113.1"
    assert not await web_chat._rate_limited(KEY_A, ip)
    assert not await web_chat._rate_limited(KEY_A, ip)
    assert not await web_chat._rate_limited(KEY_A, ip)
    assert await web_chat._rate_limited(KEY_A, ip)  # cuarta supera el tope de 3


async def test_rate_limit_de_un_tenant_no_afecta_a_otro(redis) -> None:
    ip = "203.0.113.1"
    for _ in range(5):
        await web_chat._rate_limited(KEY_A, ip)
    assert await web_chat._rate_limited(KEY_A, ip)

    # Misma IP, widget de otro tenant: cupo intacto.
    assert not await web_chat._rate_limited(KEY_B, ip)
    assert not await web_chat._rate_limited(KEY_B, ip)
    assert not await web_chat._rate_limited(KEY_B, ip)
    assert await web_chat._rate_limited(KEY_B, ip)


async def test_rate_limit_de_una_ip_no_afecta_a_otra(redis) -> None:
    for _ in range(5):
        await web_chat._rate_limited(KEY_A, "203.0.113.1")
    assert not await web_chat._rate_limited(KEY_A, "203.0.113.2")


async def test_rate_limit_key_invalida_no_crea_claves_arbitrarias(redis) -> None:
    await web_chat._rate_limited("../../" + "x" * 500, "203.0.113.1")
    await web_chat._rate_limited("a" * 129, "203.0.113.1")
    assert redis.keys() == {f"{web_chat._RATE_KEY_PREFIX}:!invalid:203.0.113.1"}


async def test_rate_limit_trafico_valido_no_gasta_el_cupo_de_fallos(redis) -> None:
    ip = "203.0.113.1"
    for key in (KEY_A, KEY_B):
        for _ in range(3):
            assert not await web_chat._rate_limited(key, ip)
    assert f"{web_chat._MISS_KEY_PREFIX}:{ip}" not in redis.keys()


def _request(peer: str, xff: str = "") -> Request:
    headers = [(b"x-forwarded-for", xff.encode())] if xff else []
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/api/v1/public/web-chat/{KEY_A}/messages",
            "headers": headers,
            "client": (peer, 40000),
        }
    )


def _request_con_cuerpo(
    cuerpo: dict[str, Any], *, origen: str = "https://tienda.example", ip: str = "198.51.100.7"
) -> Request:
    """Request de Starlette con JSON en el cuerpo, para probar las guardas del toque sin red."""
    crudo = json.dumps(cuerpo).encode()
    enviado = False

    async def receive() -> dict[str, Any]:
        nonlocal enviado
        if enviado:
            return {"type": "http.disconnect"}
        enviado = True
        return {"type": "http.request", "body": crudo, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/api/v1/public/web-chat/{KEY_A}/tap",
            "headers": [(b"origin", origen.encode())],
            "client": (ip, 40000),
        },
        receive,
    )


async def test_post_message_limita_por_ip_real_detras_del_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Detrás de un proxy de confianza el cupo es de la IP del visitante, no la
    del proxy; y al superarlo responde 429 `rate_limited` sin resolver el tenant."""
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "trusted_proxy_cidrs", "10.0.0.9/32")
    seen: list[tuple[str, str]] = []

    async def _limited(key: str, ip: str) -> bool:
        seen.append((key, ip))
        return True

    async def _no_resolve(key: str):
        raise AssertionError("no debe tocar la base si ya está limitado")

    monkeypatch.setattr(web_chat, "_rate_limited", _limited)
    monkeypatch.setattr(web_chat, "_resolve_by_key", _no_resolve)

    res = await web_chat.post_message(KEY_A, _request("10.0.0.9", "198.51.100.7"))
    assert res.status_code == 429
    assert res.body == b'{"error":"rate_limited"}'
    assert seen == [(KEY_A, "198.51.100.7")]


async def test_post_message_keys_inexistentes_cortan_por_ip(
    monkeypatch: pytest.MonkeyPatch, redis
) -> None:
    """Una key al azar por request abre un cupo nuevo cada vez; los 404 suman
    por IP y, con ese cupo lleno, la IP recibe 429 sin resolver nada. Otra IP
    sigue pasando."""
    resolved: list[str] = []

    async def _unknown(key: str):
        resolved.append(key)
        return None

    monkeypatch.setattr(web_chat, "_resolve_by_key", _unknown)

    for i in range(web_chat._MISS_LIMIT):
        res = await web_chat.post_message(f"azar{i:028d}", _request("198.51.100.7"))
        assert res.status_code == 404
    res = await web_chat.post_message("azar-otra-mas-0000000000000000", _request("198.51.100.7"))
    assert res.status_code == 429
    assert res.body == b'{"error":"rate_limited"}'
    assert len(resolved) == web_chat._MISS_LIMIT  # el 429 no llegó a la base

    res = await web_chat.post_message("azar-otra-mas-0000000000000000", _request("198.51.100.8"))
    assert res.status_code == 404


async def test_post_message_keys_conocidas_no_las_corta_el_cupo_de_fallos(
    monkeypatch: pytest.MonkeyPatch, redis
) -> None:
    """Visitantes de distintos tenants detrás de la misma IP (CGNAT): si uno
    llena el cupo de fallos con keys al azar, el widget que ya se resolvió
    (conocido) sigue pasando; una key nunca resuelta, no."""

    async def _resolve(key: str):
        if key == KEY_A:
            return "tenant-a", {"enabled": False}  # 403 tras pasar el limitador
        return None

    monkeypatch.setattr(web_chat, "_resolve_by_key", _resolve)
    ip = "198.51.100.7"

    res = await web_chat.post_message(KEY_A, _request(ip))
    assert res.status_code == 403  # resuelta: queda anotada como conocida
    for i in range(web_chat._MISS_LIMIT):
        await web_chat.post_message(f"azar{i:028d}", _request(ip))

    res = await web_chat.post_message(KEY_A, _request(ip))
    assert res.status_code == 403  # pasó el limitador
    res = await web_chat.post_message(KEY_B, _request(ip))
    assert res.status_code == 429  # no conocida: el cupo de fallos la corta


# ---------------------------------------------------------------- toque de opciones (C3)
def _config_web(**cambios: Any) -> dict[str, Any]:
    return {
        "enabled": True,
        "allowed_origins": ["https://tienda.example"],
        "turnstile": False,
        "connection_id": None,
        **cambios,
    }


async def test_tap_corta_por_rate_limit_antes_de_tocar_la_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _limited(_key: str, _ip: str) -> bool:
        return True

    async def _no_resolve(_key: str):
        raise AssertionError("el 429 no debe resolver el tenant")

    monkeypatch.setattr(web_chat, "_rate_limited", _limited)
    monkeypatch.setattr(web_chat, "_resolve_by_key", _no_resolve)
    res = await web_chat.tap_option(
        KEY_A, _request_con_cuerpo({"visitor_id": VISITANTE, "payload": "opt:x"})
    )
    assert res.status_code == 429 and res.body == b'{"error":"rate_limited"}'


async def test_tap_exige_origin_permitido(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _limited(_key: str, _ip: str) -> bool:
        return False

    async def _resolve(_key: str):
        return uuid.uuid4(), _config_web()

    monkeypatch.setattr(web_chat, "_rate_limited", _limited)
    monkeypatch.setattr(web_chat, "_resolve_by_key", _resolve)
    res = await web_chat.tap_option(
        KEY_A,
        _request_con_cuerpo(
            {"visitor_id": VISITANTE, "payload": "opt:x"}, origen="https://otro.example"
        ),
    )
    assert res.status_code == 403 and res.body == b'{"error":"origin_not_allowed"}'


@pytest.mark.parametrize("payload", ["", "hola mundo", "opt:" + "x" * 300, "opt:\x00x", "confirmar:a b"])
async def test_tap_rechaza_payloads_con_forma_invalida(
    payload: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """La forma se valida antes de la base y de Turnstile: sin espacios ni controles, ≤ 256. El
    prefijo (`opt:`, `confirmar:`, `plan:`) lo decide después el consumer."""
    async def _limited(_key: str, _ip: str) -> bool:
        return False

    async def _resolve(_key: str):
        return uuid.uuid4(), _config_web()

    monkeypatch.setattr(web_chat, "_rate_limited", _limited)
    monkeypatch.setattr(web_chat, "_resolve_by_key", _resolve)
    res = await web_chat.tap_option(
        KEY_A, _request_con_cuerpo({"visitor_id": VISITANTE, "payload": payload})
    )
    assert res.status_code == 422 and res.body == b'{"error":"invalid_payload"}'


async def test_tap_encola_el_toque_como_entrada_con_interactive_id(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """El toque entra por el MISMO stream que un mensaje, con `interactive_id`: así el consumer
    aplica el resolver de opciones, la confirmación firmada del motor o el dato del procedimiento."""
    async def _limited(_key: str, _ip: str) -> bool:
        return False

    async def _resolve(_key: str):
        return uuid.uuid4(), _config_web()

    async def _conversacion(*_a: Any, **_k: Any):
        return object()

    capturado: list[tuple[str, dict[str, Any]]] = []

    class _Redis:
        async def xadd(self, stream: str, fields: dict[str, Any]) -> None:
            capturado.append((stream, fields))

    payload = "confirmar:123e4567-e89b-12d3-a456-426614174000:1:0123456789abcdef"
    monkeypatch.setattr(web_chat, "_rate_limited", _limited)
    monkeypatch.setattr(web_chat, "_resolve_by_key", _resolve)
    monkeypatch.setattr(web_chat, "_conversacion_del_visitante", _conversacion)
    monkeypatch.setattr(web_chat, "get_redis", lambda: _Redis())

    res = await web_chat.tap_option(
        KEY_A,
        _request_con_cuerpo(
            {"visitor_id": VISITANTE, "payload": payload, "titulo": "Confirmar"}
        ),
    )
    assert res.status_code == 200
    [(stream, fields)] = capturado
    assert stream == web_chat.INBOUND_STREAM
    assert fields["interactive_id"] == payload
    assert fields["content"] == "Confirmar"
    assert fields["customer_external_id"] == f"web:{VISITANTE}"
    assert fields["provider"] == fields["channel"] == "web"
    assert fields["external_message_id"].startswith("web:")


async def test_tap_exige_visitante(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _limited(_key: str, _ip: str) -> bool:
        return False

    async def _resolve(_key: str):
        return uuid.uuid4(), _config_web()

    monkeypatch.setattr(web_chat, "_rate_limited", _limited)
    monkeypatch.setattr(web_chat, "_resolve_by_key", _resolve)
    res = await web_chat.tap_option(KEY_A, _request_con_cuerpo({"payload": "opt:x"}))
    assert res.status_code == 422 and res.body == b'{"error":"invalid_payload"}'


@pytest.mark.parametrize(
    "visitor_id",
    ["0123456789abcdef0123456789abcdef", "a" * 16, "Zz-_09" * 5, "a" * 128],
)
def test_visitor_id_que_nadie_adivina_es_valido(visitor_id: str) -> None:
    assert web_chat.visitor_id_valido(visitor_id)


@pytest.mark.parametrize(
    "visitor_id",
    ["", "v1", "juan", "visitor-1", "a" * 15, "a" * 129, "0123456789abcdef!", "0123456789 abcdef", "web:0123456789abcdef"],
)
def test_visitor_id_corto_o_con_caracteres_raros_se_rechaza(visitor_id: str) -> None:
    assert not web_chat.visitor_id_valido(visitor_id)


async def test_get_rechaza_un_visitor_id_adivinable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _found(_key: str):
        return uuid.uuid4(), {"enabled": True, "allowed_origins": ["https://a.example"]}

    monkeypatch.setattr(web_chat, "_resolve_by_key", _found)
    req = Request(
        {
            "type": "http",
            "method": "GET",
            "headers": [(b"origin", b"https://a.example")],
            "query_string": b"visitor_id=juan",
        }
    )
    res = await web_chat.get_messages(KEY_A, req)
    assert res.status_code == 422 and res.body == b'{"error":"validation"}'


async def test_get_lee_el_visitor_id_del_encabezado(monkeypatch: pytest.MonkeyPatch) -> None:
    visto: list[str] = []

    async def _found(_key: str):
        return uuid.uuid4(), {"enabled": True, "allowed_origins": ["https://a.example"]}

    async def _conversacion(_tid, _config, visitor_id):
        visto.append(visitor_id)
        return None

    monkeypatch.setattr(web_chat, "_resolve_by_key", _found)
    monkeypatch.setattr(web_chat, "_conversacion_del_visitante", _conversacion)
    req = Request(
        {
            "type": "http",
            "method": "GET",
            "headers": [(b"origin", b"https://a.example"), (b"x-visitor-id", VISITANTE.encode())],
            "query_string": b"",
        }
    )
    res = await web_chat.get_messages(KEY_A, req)
    assert res.status_code == 200 and visto == [VISITANTE]


async def test_get_rechaza_un_visitor_id_adivinable_en_el_encabezado(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _found(_key: str):
        return uuid.uuid4(), {"enabled": True, "allowed_origins": ["https://a.example"]}

    monkeypatch.setattr(web_chat, "_resolve_by_key", _found)
    req = Request(
        {
            "type": "http",
            "method": "GET",
            "headers": [(b"origin", b"https://a.example"), (b"x-visitor-id", b"juan")],
            "query_string": b"",
        }
    )
    res = await web_chat.get_messages(KEY_A, req)
    assert res.status_code == 422


async def test_post_y_tap_rechazan_un_visitor_id_adivinable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _libre(_key: str, _ip: str) -> bool:
        return False

    async def _found(_key: str):
        return uuid.uuid4(), {"enabled": True, "allowed_origins": ["https://a.example"]}

    monkeypatch.setattr(web_chat, "_rate_limited", _libre)
    monkeypatch.setattr(web_chat, "_resolve_by_key", _found)
    post = await web_chat.post_message(
        KEY_A, _request_con_cuerpo({"content": "hola", "visitor_id": "juan"}, origen="https://a.example")
    )
    assert post.status_code == 422 and post.body == b'{"error":"validation"}'
    tap = await web_chat.tap_option(
        KEY_A, _request_con_cuerpo({"visitor_id": "juan", "payload": "opt:x"}, origen="https://a.example")
    )
    assert tap.status_code == 422 and tap.body == b'{"error":"invalid_payload"}'
