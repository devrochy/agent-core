"""HU-INMO-20 · API del tablero de oportunidades y su columna en la vista global de leads (`/api/v1`)."""

from __future__ import annotations

import os
import uuid

import pytest
from _api_helpers import api_headers, uniq

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

URL = "/api/v1/pack/inmobiliario/oportunidades"


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("opapi")
    tid, _ = await onboard_tenant(
        name=f"Oportunidades {slug}",
        slug=slug,
        persona={"tone": "cercano"},
        admin_email="admin@local",
        packs=["pack_inmobiliario"],
        sembrar_ejemplos=False,
    )
    return tid


async def _cliente(tid: uuid.UUID) -> uuid.UUID:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            cliente = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uniq('n')}", name="Ana")
            session.add(cliente)
            await session.flush()
            return cliente.id


async def _asesor(tid: uuid.UUID) -> uuid.UUID:
    from pack_inmobiliario import inventario
    from sqlalchemy import text

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    admin = uuid.uuid4()
    async with get_session() as session:
        await session.execute(
            text("insert into admins (id, email, password_hash) values (:i, :e, 'x')"),
            {"i": admin, "e": f"{admin}@opapi.test"},
        )
        await session.execute(
            text("insert into tenant_user (id, tenant_id, admin_id, role) values (:i, :t, :a, 'colaborador')"),
            {"i": uuid.uuid4(), "t": tid, "a": admin},
        )
        await session.commit()
    async with tenant_scope(tid):
        await inventario.registrar_asesor(admin)
    return admin


async def test_alta_tablero_etapa_y_reasignacion(app_client) -> None:
    tid = await _negocio()
    primero, segundo = await _asesor(tid), await _asesor(tid)
    cliente = await _cliente(tid)
    h = await api_headers(app_client, tid)

    r = await app_client.post(URL, json={"customer_id": str(cliente), "tipo": "compra"}, headers=h)
    assert r.status_code == 201, r.text
    op = r.json()
    assert op["etapa"] == "nuevo" and op["asesor_admin_id"] in (str(primero), str(segundo))
    assert op["motivo_asignacion"] in ("rotacion", "zona")

    # Repetir el alta no duplica.
    repetida = await app_client.post(URL, json={"customer_id": str(cliente), "tipo": "compra"}, headers=h)
    assert repetida.json()["id"] == op["id"] and repetida.status_code == 200

    resumen = (await app_client.get(f"{URL}/resumen", headers=h)).json()
    assert {e["etapa"]: e["total"] for e in resumen["etapas"]}["nuevo"] == 1

    mover = await app_client.put(f"{URL}/{op['id']}/etapa", json={"etapa": "visita"}, headers=h)
    assert mover.status_code == 200 and mover.json()["etapa"] == "visita"
    malo = await app_client.put(f"{URL}/{op['id']}/etapa", json={"etapa": "inventada"}, headers=h)
    assert malo.status_code == 422

    otro = segundo if op["asesor_admin_id"] == str(primero) else primero
    nuevo = await app_client.put(f"{URL}/{op['id']}/asesor", json={"asesor_admin_id": str(otro)}, headers=h)
    assert nuevo.status_code == 200 and nuevo.json()["asesor_admin_id"] == str(otro)
    ajeno = await app_client.put(f"{URL}/{op['id']}/asesor", json={"asesor_admin_id": str(uuid.uuid4())}, headers=h)
    assert ajeno.status_code == 422

    ficha = (await app_client.get(f"{URL}/{op['id']}", headers=h)).json()
    assert [e["tipo"] for e in ficha["eventos"]] == ["creada", "etapa", "asignacion"]

    lista = (await app_client.get(URL, params={"etapa": "visita"}, headers=h)).json()
    assert [i["id"] for i in lista["items"]] == [op["id"]]

    # Leads globales: la vista de Clientes muestra la etapa y el asesor de la vertical (ADR-0056).
    leads = (await app_client.get("/api/v1/admin/leads", headers=h)).json()
    fila = next(i for i in leads["items"] if i["id"] == str(cliente))
    assert fila["extras"]["inmo_etapa"] == "Visita"
    assert fila["extras"]["inmo_asesor"].endswith("@opapi.test")


async def test_otro_negocio_recibe_404(app_client) -> None:
    a, b = await _negocio(), await _negocio()
    await _asesor(a)
    h_a, h_b = await api_headers(app_client, a), await api_headers(app_client, b)
    op = (await app_client.post(URL, json={"customer_id": str(await _cliente(a)), "tipo": "arriendo"}, headers=h_a)).json()
    assert (await app_client.get(f"{URL}/{op['id']}", headers=h_b)).status_code == 404
    assert (await app_client.put(f"{URL}/{op['id']}/etapa", json={"etapa": "oferta"}, headers=h_b)).status_code == 404
    assert (await app_client.get(URL, headers=h_b)).json()["total"] == 0
    # Un cliente de otro negocio no se puede abrir como oportunidad.
    sin = await app_client.post(URL, json={"customer_id": str(await _cliente(a)), "tipo": "compra"}, headers=h_b)
    assert sin.status_code == 404


def test_un_colaborador_solo_ve_las_suyas() -> None:
    from types import SimpleNamespace

    from pack_inmobiliario.oportunidades_api import _visible_para

    yo = uuid.uuid4()
    colaborador = SimpleNamespace(admin=SimpleNamespace(id=yo, role="colaborador"), tenant_id=uuid.uuid4(), tenants=[])
    assert _visible_para(colaborador) == yo  # type: ignore[arg-type]
