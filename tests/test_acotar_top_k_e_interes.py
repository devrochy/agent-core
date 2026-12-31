"""`search_memories` acota `top_k` y las tools de leads acotan `interest` (auditoría de skills core, 2026-12-02).

Lo que pide el modelo no es de fiar: `top_k` iba sin tope al `LIMIT` de la búsqueda (y lo que vuelve entra al
prompt), y `interest` se guardaba en el lead sin el tope que sí tienen el resto de los campos.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from core.composicion import core_skill
from core.composicion.core_skill import _top_k
from core.leads import tools
from core.leads.tools import LeadSkill


@pytest.mark.parametrize(
    ("pedido", "esperado"),
    [
        (None, 3),
        (0, 3),
        (5, 5),
        (10, 10),
        (11, 10),
        (10**9, 10),
        (-4, 1),
        ("7", 7),
        ("tres", 3),
        ([], 3),
        (2.9, 2),
        (float("inf"), 3),
    ],
)
def test_top_k_queda_entre_1_y_10(pedido: Any, esperado: int) -> None:
    assert _top_k(pedido) == esperado


async def test_search_memories_pasa_el_top_k_acotado(monkeypatch: pytest.MonkeyPatch) -> None:
    pedidos: list[int] = []

    async def _recall(_query: str, **kwargs: Any) -> list[str]:
        pedidos.append(kwargs["top_k"])
        return []

    monkeypatch.setattr(core_skill.vector_memory, "recall", _recall)
    ctx = SimpleNamespace(customer_id=uuid.uuid4(), conversation_id=uuid.uuid4())

    skill = core_skill.CoreSkill()
    await skill._search_memories({"query": "pizza", "top_k": 10**9}, ctx)  # type: ignore[arg-type]
    await skill._search_memories({"query": "pizza", "top_k": "muchos"}, ctx)  # type: ignore[arg-type]

    assert pedidos == [10, 3]


async def test_crear_lead_limpia_y_acota_el_interes(monkeypatch: pytest.MonkeyPatch) -> None:
    lead = SimpleNamespace(id=uuid.uuid4(), customer_id=None, name=None, phone=None, email=None, interest="")

    @asynccontextmanager
    async def _get_session():  # type: ignore[no-untyped-def]
        yield object()

    async def _asegurar(_s: Any, _t: Any, customer_id: uuid.UUID, **_k: Any) -> tuple[Any, bool]:
        lead.customer_id = customer_id
        return lead, False

    async def _nada(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(tools, "get_session", _get_session)
    monkeypatch.setattr(tools.servicio, "asegurar", _asegurar)
    monkeypatch.setattr(tools, "avisar_lead_nuevo", _nada)
    monkeypatch.setattr(tools, "_guardar_en_perfil", _nada)
    monkeypatch.setattr(tools, "get_current_tenant_id", lambda: uuid.uuid4())
    ctx = SimpleNamespace(customer_id=uuid.uuid4(), conversation_id=uuid.uuid4(), channel="whatsapp")

    await LeadSkill().crear_lead({"name": "Ana", "interest": "pizza\n\n  grande " + "x" * 2000}, ctx)  # type: ignore[arg-type]

    assert lead.interest.startswith("pizza grande x")
    assert len(lead.interest) == 500
