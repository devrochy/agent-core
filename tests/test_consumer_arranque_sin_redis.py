"""El consumer de entrantes sobrevive a un arranque con Redis caído (incidente de test y prod, 2026-12-18).

`ensure_group()` estaba fuera del `try` de `consume_loop`: con Redis caído al arrancar la API, la task moría sin log y
ningún entrante se procesaba más, aunque Redis volviera. Ahora el grupo se asegura dentro del bucle y se reintenta.
"""

from __future__ import annotations

import asyncio

import pytest

from core.orchestrator import consumer


class _RedisQueVuelve:
    """Falla `xgroup_create` las primeras `caidas` veces y luego entrega una entrada."""

    def __init__(self, caidas: int, error: Exception | None = None) -> None:
        self.caidas = caidas
        self.error = error or ConnectionError("Error 111 connecting to redis")
        self.intentos_grupo = 0
        self.entregado = False

    async def xgroup_create(self, *_a, **_k):
        self.intentos_grupo += 1
        if self.intentos_grupo <= self.caidas:
            raise self.error
        return True

    async def xreadgroup(self, *_a, **_k):
        if not self.entregado:
            self.entregado = True
            return [(consumer.INBOUND_STREAM, [("1-0", {"tenant_id": "t"})])]
        await asyncio.sleep(0.01)
        return []


async def _correr_hasta(redis: _RedisQueVuelve, monkeypatch, procesados: list[str]) -> None:
    monkeypatch.setattr(consumer, "get_redis", lambda: redis)

    async def _handle(entry_id, _fields, **_k):
        procesados.append(entry_id)

    async def _nada(*_a, **_k):
        return None

    monkeypatch.setattr(consumer, "_handle_entry", _handle)
    monkeypatch.setattr(consumer, "_reclaim_pending", _nada)
    monkeypatch.setattr(consumer, "_recortar_streams", _nada)
    dormir = asyncio.sleep
    monkeypatch.setattr(consumer.asyncio, "sleep", lambda _s: dormir(0))

    task = asyncio.create_task(consumer.consume_loop())
    try:
        for _ in range(200):
            if procesados:
                break
            await dormir(0.005)
        assert not task.done(), "el consumer no debe morir por un fallo de Redis"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_arranque_con_redis_caido_reintenta_y_procesa(monkeypatch):
    redis = _RedisQueVuelve(caidas=3)
    procesados: list[str] = []
    await _correr_hasta(redis, monkeypatch, procesados)
    assert redis.intentos_grupo == 4
    assert procesados == ["1-0"]


async def test_busygroup_no_es_fallo(monkeypatch):
    redis = _RedisQueVuelve(
        caidas=1, error=Exception("BUSYGROUP Consumer Group name already exists")
    )
    procesados: list[str] = []
    await _correr_hasta(redis, monkeypatch, procesados)
    assert redis.intentos_grupo == 1
    assert procesados == ["1-0"]


async def test_callback_registra_la_task_que_muere(monkeypatch):
    from core import main

    eventos: list[tuple[str, dict]] = []
    monkeypatch.setattr(main.log, "error", lambda evento, **kw: eventos.append((evento, kw)))

    async def _revienta():
        raise RuntimeError("boom")

    task = asyncio.create_task(_revienta())
    task.add_done_callback(main._avisar_si_muere("consumer"))
    with pytest.raises(RuntimeError):
        await task
    await asyncio.sleep(0)
    assert eventos and eventos[0][0] == "tarea_de_fondo_murio"
    assert eventos[0][1]["tarea"] == "consumer" and eventos[0][1]["error"] == "RuntimeError"
