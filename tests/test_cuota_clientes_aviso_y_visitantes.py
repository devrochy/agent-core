"""La cuota de clientes llena avisa al dueño, y el chat web limita los visitantes NUEVOS por hora.

Cada `visitor_id` nuevo crea un cliente y la cuota `clientes` del plan los cuenta a todos: rotar ids la llena, y con
ella llena el consumer descarta sin responder el primer mensaje de cualquier cliente nuevo, de cualquier canal. Aquí:
el cupo por hora de visitantes nuevos (Redis falso de `conftest.py`) y el aviso al negocio cuando se descarta.
"""

from __future__ import annotations

import uuid

import pytest

from core.api.routers import web_chat
from core.billing.enforcement import QuotaExceeded
from core.orchestrator import consumer

KEY = "widgetKeyTenantA_0123456789abcdef"
IP = "198.51.100.7"


def _id(n: int) -> str:
    return f"visitante-{n:08d}-abcdef"


@pytest.fixture
def redis(rl_redis, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(web_chat, "get_redis", lambda: rl_redis)
    monkeypatch.setattr(web_chat, "_NEW_VISITOR_IP_LIMIT", 3)
    monkeypatch.setattr(web_chat, "_NEW_VISITOR_WIDGET_LIMIT", 5)
    return rl_redis


async def test_una_ip_no_puede_rotar_ids_sin_limite(redis) -> None:
    for n in range(3):
        assert not await web_chat._visitantes_nuevos_excedidos(KEY, IP, _id(n))
    assert await web_chat._visitantes_nuevos_excedidos(KEY, IP, _id(3))  # el cuarto nuevo del mismo IP


async def test_un_visitante_que_vuelve_no_gasta_cupo(redis) -> None:
    for _ in range(20):
        assert not await web_chat._visitantes_nuevos_excedidos(KEY, IP, _id(1))


async def test_un_visitante_cortado_vuelve_a_contar_como_nuevo(redis) -> None:
    for n in range(3):
        await web_chat._visitantes_nuevos_excedidos(KEY, IP, _id(n))
    assert await web_chat._visitantes_nuevos_excedidos(KEY, IP, _id(9))
    # No quedó marcado como visto: el siguiente intento sigue siendo nuevo y sigue cortado.
    assert await web_chat._visitantes_nuevos_excedidos(KEY, IP, _id(9))


async def test_el_cupo_del_widget_acota_aunque_cambien_las_ips(redis) -> None:
    resultados = [
        await web_chat._visitantes_nuevos_excedidos(KEY, f"203.0.113.{n}", _id(n)) for n in range(7)
    ]
    assert resultados == [False] * 5 + [True] * 2


async def test_una_ip_cortada_no_gasta_el_cupo_del_widget(redis) -> None:
    for n in range(3):
        await web_chat._visitantes_nuevos_excedidos(KEY, IP, _id(n))
    for n in range(10, 20):
        assert await web_chat._visitantes_nuevos_excedidos(KEY, IP, _id(n))
    # Otra IP todavía tiene lugar: la primera no agotó el widget (3 de 5 gastados).
    assert not await web_chat._visitantes_nuevos_excedidos(KEY, "203.0.113.9", _id(50))


async def test_el_cupo_es_por_widget(redis) -> None:
    for n in range(3):
        await web_chat._visitantes_nuevos_excedidos(KEY, IP, _id(n))
    assert await web_chat._visitantes_nuevos_excedidos(KEY, IP, _id(3))
    assert not await web_chat._visitantes_nuevos_excedidos("otroWidget_0123456789abcdef", IP, _id(3))


async def test_sin_redis_deja_pasar(monkeypatch: pytest.MonkeyPatch) -> None:
    from redis.exceptions import RedisError

    class _Roto:
        async def set(self, *_a, **_k):
            raise RedisError("caído")

    monkeypatch.setattr(web_chat, "get_redis", lambda: _Roto())
    assert not await web_chat._visitantes_nuevos_excedidos(KEY, IP, _id(1))


async def test_el_aviso_de_cuota_llega_al_negocio(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = uuid.uuid4()
    avisos: list[tuple] = []

    async def _notifica(tenant_id, spec):
        avisos.append((tenant_id, spec))

    monkeypatch.setattr(consumer, "get_current_tenant_id", lambda: tenant)
    monkeypatch.setattr("core.notifications.service.notify_standalone", _notifica)
    await consumer._avisar_cuota_de_clientes()
    [(tid, spec)] = avisos
    assert tid == tenant
    assert spec.event_key == "core.clientes_quota" and spec.severity == "critical" and spec.section == "plan"


async def test_el_consumer_avisa_cuando_descarta_un_cliente_por_cuota(monkeypatch: pytest.MonkeyPatch) -> None:
    llamadas: list[str] = []

    async def _sin_cupo(_fields):
        raise QuotaExceeded("clientes", 100, 100)

    async def _avisa() -> None:
        llamadas.append("clientes")

    monkeypatch.setattr(consumer, "_resolve_conversation", _sin_cupo)
    monkeypatch.setattr(consumer, "_avisar_cuota_de_clientes", _avisa)
    await consumer._handle_inbound_scoped({"content": "hola", "channel": "whatsapp"})
    assert llamadas == ["clientes"]


async def test_otra_cuota_agotada_no_avisa_de_clientes(monkeypatch: pytest.MonkeyPatch) -> None:
    llamadas: list[str] = []

    async def _sin_cupo(_fields):
        raise QuotaExceeded("agentes", 1, 1)

    async def _avisa() -> None:
        llamadas.append("clientes")

    monkeypatch.setattr(consumer, "_resolve_conversation", _sin_cupo)
    monkeypatch.setattr(consumer, "_avisar_cuota_de_clientes", _avisa)
    await consumer._handle_inbound_scoped({"content": "hola", "channel": "whatsapp"})
    assert llamadas == []
