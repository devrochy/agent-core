"""La forma de pago que pidió el cliente se lee de los mensajes de SU conversación, con la base de verdad."""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from test_enrutamiento_especialistas import (
    _conversacion,
    _negocio,
    _proceso,  # noqa: F401  (fixture de módulo: packs y tools del proceso)
    _sql,
)

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

EFECTIVO = "efectivo_contraentrega"


async def _dice(tid: uuid.UUID, conv: uuid.UUID, texto: str, minutos: int, direccion: str = "inbound") -> None:
    await _sql(
        tid,
        "insert into messages (id, tenant_id, conversation_id, direction, sender_type, content, created_at) "
        "values (:i, :t, :c, :d, :s, :x, now() - make_interval(mins => :m))",
        i=uuid.uuid4(), t=tid, c=conv, d=direccion, s="customer" if direccion == "inbound" else "agent", x=texto, m=minutos,
    )


async def _pedida(tid: uuid.UUID, conv: Any) -> str | None:
    from pack_commerce.pago_pedido import cambiada_sin_aviso

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await cambiada_sin_aviso(conv, EFECTIVO, [EFECTIVO])


async def test_lee_solo_los_mensajes_de_la_conversacion_del_negocio() -> None:
    uno, cid = await _negocio()
    otro, _ = await _negocio()
    conv, vecina = await _conversacion(uno, cid), await _conversacion(uno, cid)
    await _dice(uno, conv, "te pago por transferencia", 5)
    assert await _pedida(uno, conv) == "transferencia"
    assert await _pedida(uno, vecina) is None, "otra conversación del mismo negocio"
    assert await _pedida(otro, conv) is None, "otro negocio no la lee"

    await _dice(uno, conv, "No tenemos transferencia; recibimos efectivo contra entrega. ¿Te sirve?", 4, "outbound")
    assert await _pedida(uno, conv) == "transferencia", "todavía no contestó"
    await _dice(uno, conv, "dale", 3)
    assert await _pedida(uno, conv) is None
