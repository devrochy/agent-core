"""HU-PERS-01 · API del acceso de una conexión (`GET|PUT /admin/connections/{id}/access`, ADR-0228)."""

from __future__ import annotations

import os
import uuid

import pytest
from _api_helpers import api_headers, uniq
from test_kernel_ingress import _filas, _negocio
from test_pausa_conexion_propia import _conexion

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


async def _correo(tid: uuid.UUID) -> uuid.UUID:
    from core.db.models import ChannelConnection
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            fila = ChannelConnection(
                tenant_id=tid, channel="email", provider="smtp", type_id="email_smtp", category="email",
                label="Correo", active=True, external_id=uniq("mail"),
            )
            session.add(fila)
            await session.flush()
            return fila.id


async def test_una_conexion_es_publica_hasta_que_se_restringe_y_queda_auditado(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "waweb")
    h = await api_headers(app_client, tid)

    r = await app_client.get(f"/api/v1/admin/connections/{cid}/access", headers=h)
    assert r.status_code == 200
    assert r.json() == {"acceso": "publico", "restringible": True, "contactos": []}

    r = await app_client.put(f"/api/v1/admin/connections/{cid}/access", headers=h, json={"acceso": "restringido"})
    assert r.status_code == 200 and r.json()["acceso"] == "restringido"
    r = await app_client.get(f"/api/v1/admin/connections/{cid}/access", headers=h)
    assert r.json()["acceso"] == "restringido"

    [fila] = await _filas(
        tid, "SELECT input FROM audit_log WHERE tenant_id = :t AND action = 'connection.access_changed'", t=tid
    )
    assert fila["input"] == {"connection_id": str(cid), "de": "publico", "a": "restringido"}


async def test_un_tipo_sin_remitente_estable_no_se_puede_restringir(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    cid = await _correo(tid)
    h = await api_headers(app_client, tid)

    r = await app_client.put(f"/api/v1/admin/connections/{cid}/access", headers=h, json={"acceso": "restringido"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_restringible"
    r = await app_client.get(f"/api/v1/admin/connections/{cid}/access", headers=h)
    assert r.json()["restringible"] is False


async def test_un_valor_inventado_se_rechaza(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "waweb")
    h = await api_headers(app_client, tid)
    r = await app_client.put(f"/api/v1/admin/connections/{cid}/access", headers=h, json={"acceso": "casi"})
    assert r.status_code == 422


async def test_la_conexion_de_otro_negocio_no_se_ve_ni_se_cambia(app_client) -> None:
    a = await _negocio(plan="empresarial")
    b = await _negocio(plan="empresarial")
    cid_b, _ = await _conexion(b, "waweb")
    h = await api_headers(app_client, a)

    assert (await app_client.get(f"/api/v1/admin/connections/{cid_b}/access", headers=h)).status_code == 404
    r = await app_client.put(f"/api/v1/admin/connections/{cid_b}/access", headers=h, json={"acceso": "restringido"})
    assert r.status_code == 404
    [fila] = await _filas(b, "SELECT acceso FROM channel_connections WHERE id = :c", c=cid_b)
    assert fila["acceso"] == "publico"
