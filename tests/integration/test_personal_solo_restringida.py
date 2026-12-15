"""HU-PERS-09 · el asistente personal solo vive en conexiones restringidas (ADR-0228 §9, ADR-0227 §8).

- **Build:** una release con un agente `personal` habilitado en una conexión pública falla con
  `personal_en_conexion_publica`; con la conexión restringida el build pasa.
- **Pasar a público:** una conexión restringida con un asistente personal no pasa a `publico` (409 con el motivo).
- **Altas de instancias:** agregar o habilitar un asistente personal en una conexión pública se rechaza.
- **Aislamiento:** lo de un negocio no afecta a otro.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from _api_helpers import api_headers
from _ayudas_sql import _modules, _sql
from test_instancias_por_conexion_api import _agents, _codigo, _con_agentes, _especialista

pytestmark = [
    pytest.mark.aislamiento,  # el tipo personal y el acceso de la conexión entre negocios (ADR-0120)
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

CODIGO = "personal_en_conexion_publica"


async def _personal(app_client, h: dict[str, str], tid: uuid.UUID, key: str = "asistente") -> str:
    """Un especialista publicado cuyo tipo es `personal` (su plantilla de origen)."""
    aid = await _especialista(app_client, h, key)
    await _sql(tid, "update agents set source_template = 'personal' where tenant_id = :t and id = :a", t=tid, a=aid)
    return aid


async def _acceso(tid: uuid.UUID, cid: uuid.UUID, valor: str) -> None:
    await _sql(tid, "update channel_connections set acceso = :v where tenant_id = :t and id = :c", v=valor, t=tid, c=cid)


async def _construir(tid: uuid.UUID, cid: uuid.UUID) -> Any:
    from core.releases.build import construir
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await construir(tid, cid, actor="test", modules=_modules())


# ---------------------------------------------------------------- build
async def test_el_build_rechaza_un_asistente_personal_en_una_conexion_publica(app_client) -> None:
    from core.releases.build import ErrorDelBuild

    tid, _cuenta, _phone, cid = await _con_agentes()
    h = await api_headers(app_client, tid)
    aid = await _personal(app_client, h, tid)
    r = await app_client.post(_agents(cid), headers=h, json={"agent_id": aid, "enabled": False})
    assert r.status_code == 201, r.text  # deshabilitado: no atiende, se puede dejar en la conexión
    iid = r.json()["id"]
    await _sql(tid, "update agent_instances set enabled = true where tenant_id = :t and id = :i", t=tid, i=iid)

    with pytest.raises(ErrorDelBuild) as error:
        await _construir(tid, cid)
    assert error.value.codigo == CODIGO
    assert "asistente" in " ".join(error.value.detalle)


async def test_el_build_pasa_si_la_conexion_es_restringida(app_client) -> None:
    tid, _cuenta, _phone, cid = await _con_agentes()
    h = await api_headers(app_client, tid)
    aid = await _personal(app_client, h, tid)
    await _acceso(tid, cid, "restringido")
    r = await app_client.post(_agents(cid), headers=h, json={"agent_id": aid})
    assert r.status_code == 201, r.text

    resultado = await _construir(tid, cid)
    assert resultado is not None


async def test_un_asistente_personal_deshabilitado_no_bloquea_el_build_de_una_conexion_publica(app_client) -> None:
    tid, _cuenta, _phone, cid = await _con_agentes()
    h = await api_headers(app_client, tid)
    aid = await _personal(app_client, h, tid)
    r = await app_client.post(_agents(cid), headers=h, json={"agent_id": aid, "enabled": False})
    assert r.status_code == 201, r.text
    assert await _construir(tid, cid) is not None


# ---------------------------------------------------------------- pasar a público
async def test_una_conexion_con_asistente_personal_no_pasa_a_publico(app_client) -> None:
    tid, _cuenta, _phone, cid = await _con_agentes()
    h = await api_headers(app_client, tid)
    aid = await _personal(app_client, h, tid)
    r = await app_client.put(f"/api/v1/admin/connections/{cid}/access", headers=h, json={"acceso": "restringido"})
    assert r.status_code == 200, r.text
    r = await app_client.post(_agents(cid), headers=h, json={"agent_id": aid})
    assert r.status_code == 201, r.text

    r = await app_client.put(f"/api/v1/admin/connections/{cid}/access", headers=h, json={"acceso": "publico"})
    assert _codigo(r) == (409, CODIGO)
    assert "asistente" in r.json()["error"]["message"].lower() or "restring" in r.json()["error"]["message"].lower()
    r = await app_client.get(f"/api/v1/admin/connections/{cid}/access", headers=h)
    assert r.json()["acceso"] == "restringido"  # no cambió

    # Quitado el asistente, vuelve a poder ser pública.
    [(iid,)] = await _sql(
        tid, "select id from agent_instances where tenant_id = :t and agent_id = :a and deleted_at is null", t=tid, a=aid
    )
    r = await app_client.delete(_agents(cid, iid), headers=h)
    assert r.status_code == 204, r.text
    r = await app_client.put(f"/api/v1/admin/connections/{cid}/access", headers=h, json={"acceso": "publico"})
    assert r.status_code == 200, r.text


async def test_no_pasa_a_publico_si_la_release_activa_todavia_lleva_al_asistente_personal(app_client) -> None:
    """Cada turno corre sobre la release congelada: apagar la instancia no lo saca hasta publicar otra."""
    tid, _cuenta, _phone, cid = await _con_agentes()
    h = await api_headers(app_client, tid)
    aid = await _personal(app_client, h, tid)
    await _acceso(tid, cid, "restringido")
    r = await app_client.post(_agents(cid), headers=h, json={"agent_id": aid})
    assert r.status_code == 201, r.text
    iid = r.json()["id"]
    release = await _construir(tid, cid)
    await _sql(
        tid, "update channel_connections set active_release_id = :r where tenant_id = :t and id = :c",
        r=release.release_id, t=tid, c=cid,
    )
    r = await app_client.patch(_agents(cid, iid), headers=h, json={"enabled": False})
    assert r.status_code == 200, r.text  # la instancia ya está apagada, pero la release activa la lleva

    r = await app_client.put(f"/api/v1/admin/connections/{cid}/access", headers=h, json={"acceso": "publico"})
    assert _codigo(r) == (409, CODIGO)


# ---------------------------------------------------------------- promover una release con asistente personal
async def test_no_se_promueve_una_release_con_asistente_personal_en_una_conexion_publica(app_client) -> None:
    from core.releases.promocion import ConflictoDeRelease, promover
    from core.shared.tenant import tenant_scope

    tid, _cuenta, _phone, cid = await _con_agentes()
    h = await api_headers(app_client, tid)
    aid = await _personal(app_client, h, tid)
    await _acceso(tid, cid, "restringido")
    r = await app_client.post(_agents(cid), headers=h, json={"agent_id": aid})
    assert r.status_code == 201, r.text
    iid = r.json()["id"]
    release = await _construir(tid, cid)  # el build pasa: la conexión es restringida

    # Se apaga el asistente y la conexión pasa a pública; la release construida antes lo sigue llevando.
    assert (await app_client.patch(_agents(cid, iid), headers=h, json={"enabled": False})).status_code == 200
    r = await app_client.put(f"/api/v1/admin/connections/{cid}/access", headers=h, json={"acceso": "publico"})
    assert r.status_code == 200, r.text

    async with tenant_scope(tid):
        with pytest.raises(ConflictoDeRelease) as error:
            await promover(tid, cid, release.release_id, actor="test")
    assert error.value.codigo == CODIGO


# ---------------------------------------------------------------- altas de instancias
async def test_no_se_agrega_ni_se_habilita_un_asistente_personal_en_una_conexion_publica(app_client) -> None:
    tid, _cuenta, _phone, cid = await _con_agentes()
    h = await api_headers(app_client, tid)
    aid = await _personal(app_client, h, tid)

    r = await app_client.post(_agents(cid), headers=h, json={"agent_id": aid})
    assert _codigo(r) == (409, CODIGO)

    # Deshabilitado sí puede estar; habilitarlo en una conexión pública, no.
    r = await app_client.post(_agents(cid), headers=h, json={"agent_id": aid, "enabled": False})
    assert r.status_code == 201, r.text
    r = await app_client.patch(_agents(cid, r.json()["id"]), headers=h, json={"enabled": True})
    assert _codigo(r) == (409, CODIGO)


async def test_un_asistente_personal_se_agrega_en_una_conexion_restringida(app_client) -> None:
    tid, _cuenta, _phone, cid = await _con_agentes()
    h = await api_headers(app_client, tid)
    aid = await _personal(app_client, h, tid)
    await _acceso(tid, cid, "restringido")
    r = await app_client.post(_agents(cid), headers=h, json={"agent_id": aid})
    assert r.status_code == 201, r.text


async def test_otros_agentes_se_agregan_a_una_conexion_publica_como_siempre(app_client) -> None:
    tid, _cuenta, _phone, cid = await _con_agentes()
    h = await api_headers(app_client, tid)
    ventas = await _especialista(app_client, h, "ventas")
    r = await app_client.post(_agents(cid), headers=h, json={"agent_id": ventas})
    assert r.status_code == 201, r.text


# ---------------------------------------------------------------- caminos que copian o eligen agentes
async def test_clonar_a_una_conexion_publica_deja_afuera_al_asistente_personal(app_client) -> None:
    from _ayudas_sql import _conexion

    from core.agents.instancias import clonar_instancias
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, _cuenta, _phone, origen = await _con_agentes()
    h = await api_headers(app_client, tid)
    aid = await _personal(app_client, h, tid)
    await _acceso(tid, origen, "restringido")
    assert (await app_client.post(_agents(origen), headers=h, json={"agent_id": aid})).status_code == 201

    publica = await _conexion(tid, "instagram_meta", channel="instagram")
    async with tenant_scope(tid):
        async with get_session() as session:
            resultado = await clonar_instancias(session, tid, origen, publica)
    assert [motivo for _i, motivo in resultado.omitidas] == [CODIGO]
    claves = {f[0] for f in await _sql(
        tid,
        "select a.key from agent_instances i join agents a on a.tenant_id = i.tenant_id and a.id = i.agent_id "
        "where i.tenant_id = :t and i.connection_id = :c and i.deleted_at is null", t=tid, c=publica,
    )}
    assert "asistente" not in claves

    # Una conexión restringida sí recibe la copia completa.
    restringida = await _conexion(tid, "instagram_meta", channel="instagram")
    await _acceso(tid, restringida, "restringido")
    async with tenant_scope(tid):
        async with get_session() as session:
            resultado = await clonar_instancias(session, tid, origen, restringida)
    assert not resultado.omitidas


async def test_el_asistente_personal_nunca_es_el_especialista_por_defecto_del_negocio(app_client) -> None:
    from core.agents.instancias import especialista_por_defecto
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, _cuenta, _phone, cid = await _con_agentes()
    h = await api_headers(app_client, tid)
    aid = await _personal(app_client, h, tid)
    await _acceso(tid, cid, "restringido")
    # Es el único especialista habilitado y por defecto de la conexión restringida...
    await _sql(tid, "update agent_instances set is_default = false where tenant_id = :t and connection_id = :c and role = 'specialist'", t=tid, c=cid)
    r = await app_client.post(_agents(cid), headers=h, json={"agent_id": aid, "is_default": True})
    assert r.status_code == 201, r.text
    # ...pero una conexión nueva (pública) no lo hereda como el por defecto del negocio.
    async with tenant_scope(tid):
        async with get_session() as session:
            elegido = await especialista_por_defecto(session, tid)
    assert str(elegido) != aid


# ---------------------------------------------------------------- aislamiento
async def test_el_asistente_personal_de_un_negocio_no_afecta_a_otro(app_client) -> None:
    from core.agents import personal
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    a, _ca, _pa, cid_a = await _con_agentes()
    b, _cb, _pb, cid_b = await _con_agentes()
    ha = await api_headers(app_client, a)
    aid = await _personal(app_client, ha, a)
    await _acceso(a, cid_a, "restringido")
    assert (await app_client.post(_agents(cid_a), headers=ha, json={"agent_id": aid})).status_code == 201

    async with tenant_scope(b):
        async with get_session() as session:
            assert await personal.personales_habilitados(session, b, cid_b) == []
            # Pedir las conexiones de otro negocio no devuelve nada, ni con su id.
            assert await personal.personales_habilitados(session, b, cid_a) == []
            assert await personal.acceso_de(session, b, cid_a) is None
