"""Una cuota queda `pagada` solo cuando lo pagado cubre su valor (HU-COB-07, hallazgo del 2026-12-22).

En test, dos pagos de $100 del gestor dejaron «pagadas» cuotas de $198.000: `_aplicar_visita` marcaba
la cuota sin mirar el monto. Un pago menor queda como abono de la cuota (un `Pago` con su `cuota_id`)
y la cuota sigue `pendiente`; el saldo del préstamo y la caja se mueven por el monto real.
Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from test_pack_cobranza_permisos_gestor import (
    PW,
    TODOS,
    Escenario,
    _escenario,
    _fijar_permisos,
    _pago,
    _saldo,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

ADMIN = "/api/v1/pack/cobranza"
VALOR_CUOTA = 10000  # cada cuota del escenario vale 10.000; el préstamo debe 130.000


async def _nuevo(app_client, clave: str) -> Escenario:
    esc = await _escenario(app_client, f"pparcial-{clave}")
    await _fijar_permisos(esc, set(TODOS))
    return esc


async def _estatus(esc: Escenario, cuota_id: uuid.UUID) -> str:
    from pack_cobranza.models import Cuota

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            return (await session.get(Cuota, cuota_id)).estatus  # type: ignore[union-attr]


async def _caja(esc: Escenario) -> float:
    from pack_cobranza.models import Caja
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            caja = (await session.execute(select(Caja).where(Caja.cartera_id == esc.cartera_id))).scalar_one_or_none()
            return float(caja.saldo_actual) if caja is not None else 0.0


async def _pagos_de(esc: Escenario, cuota_id: uuid.UUID) -> list[Any]:
    from pack_cobranza.models import Pago
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            q = select(Pago).where(Pago.cuota_id == cuota_id, Pago.deleted_at.is_(None)).order_by(Pago.created_at)
            return list((await session.execute(q)).scalars().all())


async def _pagar(app_client, esc: Escenario, cuota_id: uuid.UUID, valor: float):
    return await app_client.post(
        f"{esc.ruta}/visitas/pago", json=_pago(esc, cuotaId=str(cuota_id), valor=valor), headers=esc.h()
    )


async def test_pago_parcial_del_gestor_no_deja_la_cuota_pagada(app_client) -> None:
    esc = await _nuevo(app_client, "parcial")
    cuota = esc.cuota_ids[0]
    saldo, caja = await _saldo(esc), await _caja(esc)

    r = await _pagar(app_client, esc, cuota, 100)

    assert r.status_code == 201, r.text
    assert await _estatus(esc, cuota) == "pendiente"
    assert [float(p.valor) for p in await _pagos_de(esc, cuota)] == [100.0]  # el abono queda en la cuota
    assert await _saldo(esc) == saldo - 100
    assert await _caja(esc) == caja + 100


async def test_dos_pagos_parciales_que_cubren_la_cuota_la_dejan_pagada(app_client) -> None:
    esc = await _nuevo(app_client, "dos")
    cuota = esc.cuota_ids[0]
    saldo = await _saldo(esc)

    assert (await _pagar(app_client, esc, cuota, 4000)).status_code == 201
    assert await _estatus(esc, cuota) == "pendiente"
    assert (await _pagar(app_client, esc, cuota, VALOR_CUOTA - 4000)).status_code == 201

    assert await _estatus(esc, cuota) == "pagada"
    assert await _saldo(esc) == saldo - VALOR_CUOTA


async def test_pago_exacto_deja_la_cuota_pagada(app_client) -> None:
    esc = await _nuevo(app_client, "exacto")
    cuota = esc.cuota_ids[0]
    saldo, caja = await _saldo(esc), await _caja(esc)

    assert (await _pagar(app_client, esc, cuota, VALOR_CUOTA)).status_code == 201

    assert await _estatus(esc, cuota) == "pagada"
    assert await _saldo(esc) == saldo - VALOR_CUOTA
    assert await _caja(esc) == caja + VALOR_CUOTA


async def test_pago_mayor_a_la_cuota_dentro_del_saldo_la_deja_pagada(app_client) -> None:
    esc = await _nuevo(app_client, "mayor-cuota")
    cuota = esc.cuota_ids[0]
    saldo = await _saldo(esc)

    assert (await _pagar(app_client, esc, cuota, 15000)).status_code == 201

    assert await _estatus(esc, cuota) == "pagada"
    assert await _saldo(esc) == saldo - 15000  # el saldo baja por lo que entró, no por el valor de la cuota


async def test_pago_mayor_al_saldo_se_rechaza_sin_tocar_cuota_saldo_ni_caja(app_client) -> None:
    esc = await _nuevo(app_client, "mayor-saldo")
    cuota = esc.cuota_ids[0]
    saldo, caja = await _saldo(esc), await _caja(esc)

    r = await _pagar(app_client, esc, cuota, saldo + 5000)

    assert r.status_code == 400, r.text
    assert r.json()["code"] == "exceeds_balance"
    assert await _estatus(esc, cuota) == "pendiente"
    assert await _pagos_de(esc, cuota) == []
    assert await _saldo(esc) == saldo
    assert await _caja(esc) == caja


async def test_borrar_uno_de_dos_pagos_devuelve_la_cuota_a_pendiente(app_client) -> None:
    esc = await _nuevo(app_client, "borrar")
    cuota = esc.cuota_ids[0]
    saldo, caja = await _saldo(esc), await _caja(esc)
    await _pagar(app_client, esc, cuota, 4000)
    await _pagar(app_client, esc, cuota, VALOR_CUOTA - 4000)
    assert await _estatus(esc, cuota) == "pagada"

    segundo = (await _pagos_de(esc, cuota))[-1]
    r = await app_client.request(
        "DELETE", f"{esc.ruta}/pagos/{segundo.id}", json={"password": PW, "motivo": "error"}, headers=esc.h()
    )

    assert r.status_code == 200, r.text
    assert await _estatus(esc, cuota) == "pendiente"  # lo que queda (4.000) ya no cubre la cuota
    assert await _saldo(esc) == saldo - 4000
    assert await _caja(esc) == caja + 4000


async def test_pago_parcial_desde_el_panel_no_deja_la_cuota_pagada(app_client) -> None:
    esc = await _nuevo(app_client, "panel")
    cuota = esc.cuota_ids[0]
    login = await app_client.post("/api/v1/auth/login", json={"identifier": esc.owner_email, "password": PW})
    assert login.status_code == 200, login.text
    h = {"Authorization": f"Bearer {login.json()['token']}", "X-Tenant-Id": str(esc.tid)}
    saldo = await _saldo(esc)

    r = await app_client.post(
        f"{ADMIN}/loans/{esc.prestamo_id}/payments", json={"valor": 100, "cuota_id": str(cuota)}, headers=h
    )

    assert r.status_code == 204, r.text
    assert await _estatus(esc, cuota) == "pendiente"
    assert await _saldo(esc) == saldo - 100
