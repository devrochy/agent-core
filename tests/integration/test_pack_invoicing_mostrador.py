"""ADR-0231 · factura de una venta de mostrador, contra la BD real.

- Cliente genérico («mostrador / sin datos») + negocio que permite consumidor final: sale de inmediato, sin esperar `datos_hasta`.
- Sin permiso de consumidor final: espera datos como cualquier otra factura.
- Un cliente real sin datos no se salta la espera, aunque venda el mostrador.
- `efectivo` y `datafono` se emiten solos en modo automático; la transferencia sigue pidiendo aprobación.
"""

from __future__ import annotations

import os
import uuid

import pytest
from _api_helpers import uniq
from test_pack_invoicing_factura import _cliente, _config, _evento, _negocio, _payload, _una

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


async def _generico(tid: uuid.UUID) -> uuid.UUID:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        c = Customer(tenant_id=tid, channel="manual", external_id="mostrador:sin-datos", name="Mostrador")
        session.add(c)
        await session.flush()
        return c.id


def _venta(cliente: uuid.UUID, metodo: str = "efectivo") -> dict:
    return _payload(cliente, metodo=metodo, channel="mostrador", conversation_id="", public_order_number=uniq("OC"))


async def test_generico_con_permiso_sale_a_consumidor_final_de_inmediato() -> None:
    tid = await _negocio()
    await _config(tid, mode="automatico", allow_final_consumer=True)
    await _evento(tid, "order.paid", _venta(await _generico(tid)))
    f = await _una(tid)
    assert f.status == "emitiendo" and f.datos_hasta is None
    assert f.customer_data["tax_regime"] == "consumidor_final"


async def test_generico_sin_permiso_espera_datos() -> None:
    tid = await _negocio()
    await _config(tid, mode="automatico", allow_final_consumer=False)
    await _evento(tid, "order.paid", _venta(await _generico(tid)))
    f = await _una(tid)
    assert f.status == "esperando_datos" and f.datos_hasta is not None


async def test_cliente_real_sin_datos_no_se_salta_la_espera() -> None:
    tid = await _negocio()
    await _config(tid, mode="automatico", allow_final_consumer=True)
    await _evento(tid, "order.paid", _venta(await _cliente(tid, completo=False)))
    assert (await _una(tid)).status == "esperando_datos"


async def test_transferencia_de_mostrador_sigue_pidiendo_aprobacion() -> None:
    tid = await _negocio()
    await _config(tid, mode="automatico", allow_final_consumer=True)
    await _evento(tid, "order.paid", _venta(await _generico(tid), "transferencia"))
    assert (await _una(tid)).status == "pendiente_aprobacion"
