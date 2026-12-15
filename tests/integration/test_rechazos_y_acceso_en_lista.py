"""HU-PERS-04 (backend) · rechazos recientes de una conexión y `acceso` en la lista de conexiones (ADR-0228)."""

from __future__ import annotations

import os
import uuid

import pytest
from _api_helpers import api_headers
from test_acceso_restringido import _acceso, _campos, _entrar
from test_kernel_ingress import _inmediato, _negocio
from test_pausa_conexion_propia import _conexion

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

_API = "/api/v1/admin/connections"


async def _rechazar(tid: uuid.UUID, cid: uuid.UUID, ext: str, n: int) -> list[str]:
    remitentes = [f"whatsapp:+5730099900{i:02d}" for i in range(n)]
    for r in remitentes:
        await _entrar(tid, _campos(tid, cid, ext, r, content="hola, secreto-que-no-debe-salir"))
    return remitentes


async def test_los_rechazos_recientes_traen_canal_remitente_y_hora_sin_contenido(
    app_client, monkeypatch
) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    [remitente] = await _rechazar(tid, cid, ext, 1)

    r = await app_client.get(f"{_API}/{cid}/access/rejections", headers=h)

    assert r.status_code == 200, r.text
    [item] = r.json()["items"]
    assert item["canal"] == "whatsapp" and item["remitente"] == remitente and item["at"]
    assert "secreto" not in r.text and set(item) == {"canal", "remitente", "at"}


async def test_los_rechazos_vienen_del_mas_reciente_al_mas_antiguo_y_con_tope(
    app_client, monkeypatch
) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    remitentes = await _rechazar(tid, cid, ext, 5)

    items = (await app_client.get(f"{_API}/{cid}/access/rejections", headers=h)).json()["items"]
    assert [i["remitente"] for i in items] == list(reversed(remitentes))
    items = (await app_client.get(f"{_API}/{cid}/access/rejections?limit=2", headers=h)).json()[
        "items"
    ]
    assert [i["remitente"] for i in items] == list(reversed(remitentes))[:2]
    assert (
        await app_client.get(f"{_API}/{cid}/access/rejections?limit=500", headers=h)
    ).status_code == 422


async def test_los_rechazos_de_otra_conexion_u_otro_negocio_no_se_ven(
    app_client, monkeypatch
) -> None:
    _inmediato(monkeypatch)
    a = await _negocio(plan="empresarial")
    b = await _negocio(plan="empresarial")
    ca1, ext_a1 = await _conexion(a, "waweb")
    ca2, _ = await _conexion(a, "manual")
    cb, ext_b = await _conexion(b, "waweb")
    for t, c in ((a, ca1), (a, ca2), (b, cb)):
        await _acceso(t, c, "restringido")
    await _rechazar(a, ca1, ext_a1, 1)
    await _rechazar(b, cb, ext_b, 2)
    h = await api_headers(app_client, a)

    assert (
        len((await app_client.get(f"{_API}/{ca1}/access/rejections", headers=h)).json()["items"])
        == 1
    )
    assert (await app_client.get(f"{_API}/{ca2}/access/rejections", headers=h)).json()[
        "items"
    ] == []
    assert (await app_client.get(f"{_API}/{cb}/access/rejections", headers=h)).status_code == 404


async def test_sin_sesion_no_hay_rechazos_y_la_conexion_inexistente_es_404(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "waweb")
    assert (await app_client.get(f"{_API}/{cid}/access/rejections")).status_code in (401, 403)
    h = await api_headers(app_client, tid)
    assert (
        await app_client.get(f"{_API}/{uuid.uuid4()}/access/rejections", headers=h)
    ).status_code == 404


async def test_la_lista_de_conexiones_trae_el_acceso_de_cada_una(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    publica, _ = await _conexion(tid, "waweb")
    restringida, _ = await _conexion(tid, "manual")
    await _acceso(tid, restringida, "restringido")
    h = await api_headers(app_client, tid)

    items = (await app_client.get(_API, headers=h)).json()["items"]
    por_id = {i["id"]: i for i in items}
    assert por_id[str(publica)]["acceso"] == "publico"
    assert por_id[str(restringida)]["acceso"] == "restringido"


async def test_los_destinos_del_asistente_de_creacion_traen_el_acceso(app_client) -> None:
    from test_personal_solo_restringida import _personal

    tid = await _negocio(plan="empresarial")
    h = await api_headers(app_client, tid)
    aid = await _personal(app_client, h, tid)
    publica, _ = await _conexion(tid, "waweb")
    restringida, _ = await _conexion(tid, "manual")
    await _acceso(tid, restringida, "restringido")

    r = await app_client.get(f"/api/v1/admin/agents/{aid}/publish-targets", headers=h)

    assert r.status_code == 200, r.text
    por_id = {t["connection_id"]: t["acceso"] for t in r.json()["items"]}
    assert por_id[str(publica)] == "publico" and por_id[str(restringida)] == "restringido"


async def test_publicar_un_asistente_personal_en_una_conexion_publica_se_rechaza_con_el_motivo_antes_de_escribir(
    app_client,
) -> None:
    from test_kernel_ingress import _filas
    from test_personal_solo_restringida import _personal

    tid = await _negocio(plan="empresarial")
    h = await api_headers(app_client, tid)
    aid = await _personal(app_client, h, tid)
    publica, _ = await _conexion(tid, "waweb")
    antes = await _filas(
        tid, "SELECT count(*) AS n FROM agent_instances WHERE tenant_id = :t", t=tid
    )

    r = await app_client.post(
        f"/api/v1/admin/agents/{aid}/publish", headers=h, json={"connection_ids": [str(publica)]}
    )

    assert r.status_code == 422, r.text
    assert "restringid" in r.json()["error"]["fields"]["connection_ids[0]"]
    assert (
        await _filas(tid, "SELECT count(*) AS n FROM agent_instances WHERE tenant_id = :t", t=tid)
        == antes
    )
