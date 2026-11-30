"""Panel: promesas, cambios de cliente con aprobación y permisos del gestor (HU-COB-06).

Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from test_pack_cobranza_permisos_gestor import PW, TODOS, Escenario, _escenario, _fijar_permisos

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

ADMIN = "/api/v1/pack/cobranza"


async def _owner(app_client, esc: Escenario) -> dict[str, str]:
    login = await app_client.post("/api/v1/auth/login", json={"identifier": esc.owner_email, "password": PW})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['token']}", "X-Tenant-Id": str(esc.tid)}


async def _nuevo(app_client, slug: str):
    esc = await _escenario(app_client, slug)
    await _fijar_permisos(esc, set(TODOS))
    return esc, await _owner(app_client, esc)


async def test_estado_de_la_promesa(app_client) -> None:
    from pack_cobranza.models import Promesa

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc, h = await _nuevo(app_client, "adm-promesa")
    async with tenant_scope(esc.tid):
        async with get_session() as session:
            p = Promesa(
                tenant_id=esc.tid, prestamo_id=esc.prestamo_id, cliente_id=esc.cliente_id,
                fecha_prometida=date.today() + timedelta(days=2), valor_prometido=Decimal(20000),
            )
            session.add(p)
            await session.flush()
            pid = p.id

    assert any(x["id"] == str(pid) for x in (await app_client.get(f"{ADMIN}/promises", headers=h)).json())
    assert (await app_client.post(f"{ADMIN}/promises/{pid}/status", json={"estado": "cumplida"}, headers=h)).status_code == 204
    assert (await app_client.post(f"{ADMIN}/promises/{pid}/status", json={"estado": "volando"}, headers=h)).status_code == 400
    assert (await app_client.post(f"{ADMIN}/promises/{uuid.uuid4()}/status", json={"estado": "cumplida"}, headers=h)).status_code == 404

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            assert (await session.get(Promesa, pid)).estado == "cumplida"


async def _cambio(esc, campos: dict) -> uuid.UUID:
    from pack_cobranza.models import CambioCliente

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            c = CambioCliente(
                tenant_id=esc.tid, cliente_id=esc.cliente_id, campos_propuestos=campos, solicitado_por_rol="gestor"
            )
            session.add(c)
            await session.flush()
            return c.id


async def test_cambio_de_cliente_se_aprueba_o_rechaza_una_sola_vez(app_client) -> None:
    from pack_cobranza.models import Cliente

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc, h = await _nuevo(app_client, "adm-cambio")
    aprobable = await _cambio(esc, {"nombre": "Nombre Nuevo", "lat": 1.0, "campo_raro": "x"})
    rechazable = await _cambio(esc, {"nombre": "No Debe Aplicarse"})

    pendientes = await app_client.get(f"{ADMIN}/client-changes", headers=h)
    assert {aprobable, rechazable} <= {uuid.UUID(c["id"]) for c in pendientes.json()}

    mala = await app_client.post(f"{ADMIN}/client-changes/{aprobable}/decision", json={"decision": "quizas"}, headers=h)
    assert mala.status_code == 400, mala.text

    ok = await app_client.post(f"{ADMIN}/client-changes/{aprobable}/decision", json={"decision": "aprobar"}, headers=h)
    assert ok.status_code == 200 and ok.json()["estado"] == "aprobado", ok.text
    otra = await app_client.post(f"{ADMIN}/client-changes/{aprobable}/decision", json={"decision": "rechazar"}, headers=h)
    assert otra.status_code == 400, otra.text  # ya revisado

    no = await app_client.post(
        f"{ADMIN}/client-changes/{rechazable}/decision", json={"decision": "rechazar", "motivo": "no corresponde"}, headers=h
    )
    assert no.status_code == 200 and no.json()["motivo_rechazo"] == "no corresponde", no.text

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            cli = await session.get(Cliente, esc.cliente_id)
            assert cli.nombre == "Nombre Nuevo"  # solo se aplican campos permitidos; el rechazado no toca nada
    assert (await app_client.post(f"{ADMIN}/client-changes/{uuid.uuid4()}/decision", json={"decision": "aprobar"}, headers=h)).status_code == 404


async def test_permisos_del_gestor_desde_el_panel(app_client) -> None:
    esc, h = await _nuevo(app_client, "adm-permisos")
    url = f"{ADMIN}/collectors/{esc.gestor_id}/permissions"

    leido = await app_client.get(url, headers=h)
    assert leido.status_code == 200, leido.text
    catalogo = leido.json()["catalogo"]
    assert len(catalogo) >= 10

    guardado = await app_client.put(url, json={"permisos": [catalogo[0], "no_existe"]}, headers=h)
    assert guardado.status_code == 200, guardado.text
    assert guardado.json()["activos"] == [catalogo[0]]  # los desconocidos se ignoran
    vacio = await app_client.put(url, json={"permisos": []}, headers=h)
    assert vacio.json()["activos"] == []

    for metodo in ("get", "put"):
        r = await getattr(app_client, metodo)(
            f"{ADMIN}/collectors/{uuid.uuid4()}/permissions", headers=h, **({"json": {"permisos": []}} if metodo == "put" else {})
        )
        assert r.status_code == 404, r.text
