"""`core.agents.sincronizar_pagos`: lo que se puede probar sin base."""

from __future__ import annotations

import uuid

import pytest

from core.agents import sincronizar_pagos as sp


def test_diferencia_lista_lo_que_se_agrega_y_lo_que_se_quita() -> None:
    antes = {"procedures": [{"id": "a"}, {"id": "b"}]}
    despues = {"procedures": [{"id": "b"}, {"id": "c"}]}
    assert sp.diferencia(antes, despues) == {"agrega": ["c"], "quita": ["a"]}
    assert sp.diferencia({}, {}) == {"agrega": [], "quita": []}


def test_comparable_ignora_el_modelo_que_fija_el_publicar() -> None:
    a = {"model": {"primary": "x", "router": "y", "temperature": 0.2}, "persona": {"n": 1}}
    b = {"model": {"primary": "otro", "router": "otro", "temperature": 0.2}, "persona": {"n": 1}}
    assert sp.comparable(a) == sp.comparable(b)
    assert sp.comparable({"model": {"temperature": 0.3}}) != sp.comparable(b)


@pytest.mark.asyncio
async def test_sincronizar_tras_cambio_de_pagos_nunca_lanza(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _falla(*_a: object, **_k: object) -> None:
        raise RuntimeError("se cayó la sincronización")

    monkeypatch.setattr(sp, "sincronizar_negocio", _falla)
    # El dueño ya guardó su cambio de pagos: un fallo aquí queda en el log, no en la respuesta.
    assert await sp.sincronizar_tras_cambio_de_pagos(uuid.uuid4()) is None
    assert await sp.sincronizar_tras_cambio_de_pagos(uuid.uuid4(), uuid.uuid4()) is None


@pytest.mark.asyncio
async def test_sincronizar_tras_cambio_de_pagos_publica_solo_el_agente_pedido(monkeypatch: pytest.MonkeyPatch) -> None:
    llamadas: list[dict[str, object]] = []

    async def _registra(tenant_id: uuid.UUID, **kwargs: object) -> dict[str, object]:
        llamadas.append({"tenant_id": tenant_id, **kwargs})
        return {"tenant_id": str(tenant_id), "agentes": []}

    monkeypatch.setattr(sp, "sincronizar_negocio", _registra)
    tid, aid, admin = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await sp.sincronizar_tras_cambio_de_pagos(tid, aid, admin_id=admin, puede_publicar=False)
    assert llamadas == [
        {
            "tenant_id": tid,
            "aplicar": True,
            "publicar": True,
            "actor": f"admin:{admin}",
            "agent_id": aid,
            "admin_id": admin,
            "puede_publicar": False,
        }
    ]
