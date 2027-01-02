"""A-109 · el único especialista de una conexión se puede quitar y archivar (ADR-0205, adenda 2027-01-02).

Antes la API respondía 409 `default_required`: sin otro especialista no había a quién volver por defecto y el dueño no
podía sacarlo nunca. Recorrido del dueño: quitar → publicar la versión → archivar. Después atiende el Coordinador.
Siguen en pie las demás protecciones. Sin LLM ni red (modelo guionado).
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from test_coordinador_receptor import (  # noqa: F401  (fixture)
    _alta_con_agent_os,
    _negocio_sin_especialistas,
    _publicar,
    _roles,
)
from test_editor_agentes_api import _dueno
from test_habilidades_por_agente_loop import (  # noqa: F401  (fixture)
    _conversacion,
    _proceso,
    _sql,
    _turno,
)
from test_releases_por_conexion import _activa, _asignar, _mensaje
from test_releases_por_conexion import _conversacion as _conversacion_simple

from core.agents.recepcion import TOOLS_RECEPCION

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


def _agentes(cid: uuid.UUID, iid: str | None = None) -> str:
    return f"/api/v1/admin/connections/{cid}/agents" + (f"/{iid}" if iid else "")


def _codigo(r: Any) -> tuple[int, str]:
    return r.status_code, r.json()["error"]["code"]


async def _instancias(app_client, h: dict[str, str], cid: uuid.UUID) -> dict[str, dict[str, Any]]:
    r = await app_client.get(_agentes(cid), headers=h)
    assert r.status_code == 200, r.text
    return {i["agent_id"]: i for i in r.json()}


async def _construir(app_client, h: dict[str, str], cid: uuid.UUID) -> str:
    """Con `_activar`, lo que hace el panel en Conexiones: construir la versión y activarla."""
    r = await app_client.post(f"/api/v1/admin/connections/{cid}/releases", headers=h, json={})
    assert r.status_code == 201, r.text
    return r.json()["release"]["id"]


async def _activar(app_client, h: dict[str, str], cid: uuid.UUID, rid: str) -> Any:
    return await app_client.post(f"/api/v1/admin/connections/{cid}/releases/{rid}/promote", headers=h, json={})


async def _medir_sin_modelo(tid: uuid.UUID, cid: uuid.UUID, rid: str) -> str:
    """La tarea que encola el gate cerrado. Sin especialistas no hay escenarios que correr: no llega al modelo."""
    from core.releases.corredor import medir
    from core.shared.tenant import tenant_scope

    async def _ejecutor(_entrada: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("no debería medir con el modelo")

    async with tenant_scope(tid):
        return (await medir(tid, cid, uuid.UUID(rid), ejecutor=_ejecutor)).estado


async def _archivar(app_client, h: dict[str, str], aid: str) -> Any:
    return await app_client.patch(f"/api/v1/admin/agents/{aid}", headers=h, json={"status": "archived"})


@pytest.mark.parametrize("gate_cerrado", [False, True])
async def test_quitar_publicar_y_archivar_al_unico_deja_atendiendo_al_coordinador(
    app_client, monkeypatch, gate_cerrado: bool
) -> None:
    tid, cid = await _negocio_sin_especialistas()
    h = await _dueno(app_client, tid)
    aid = (await _publicar(app_client, h, cid))["agent_id"]
    if gate_cerrado:
        await _sql(
            tid, "update tenants set settings = coalesce(settings, '{}') || '{\"evals\": {\"gate\": \"cerrado\"}}' "
            "where id = :t", t=tid,
        )
    abierta = await _conversacion_simple(tid, cid)
    t0 = datetime.now(UTC) - timedelta(minutes=30)
    await _mensaje(tid, abierta, t0)
    assert (await _asignar(tid, cid, abierta)).foco.role == "specialist"

    instancias = await _instancias(app_client, h, cid)
    unico = instancias[aid]
    assert unico["is_default"] and [i["role"] for i in instancias.values()].count("specialist") == 1
    assert _codigo(await _archivar(app_client, h, aid)) == (409, "agent_in_use")
    assert (await app_client.delete(_agentes(cid, unico["id"]), headers=h)).status_code == 204
    assert [i["role"] for i in (await _instancias(app_client, h, cid)).values()] == ["core"]

    # Hasta publicar sigue atendiendo desde la versión activa: no se archiva.
    assert _codigo(await _archivar(app_client, h, aid)) == (409, "agent_in_release")
    rid = await _construir(app_client, h, cid)
    r = await _activar(app_client, h, cid, rid)
    if gate_cerrado:
        assert _codigo(r) == (409, "gate_pendiente")
        assert await _medir_sin_modelo(tid, cid, rid) == "sin_escenarios"
        r = await _activar(app_client, h, cid, rid)
    assert r.status_code == 200, r.text
    activa = await _activa(tid, cid)
    assert await _roles(tid, activa) == ["core"]
    r = await _archivar(app_client, h, aid)
    assert r.status_code == 200 and r.json()["status"] == "archived", r.text

    # Una conversación en curso conserva su versión; una conversación nueva la atiende el Coordinador con su set cerrado.
    await _mensaje(tid, abierta, t0 + timedelta(minutes=1))
    sigue = await _asignar(tid, cid, abierta)
    assert sigue.release_id != activa and sigue.foco.role == "specialist"
    conv = await _conversacion(tid, cid)
    guion = await _turno(tid, conv, monkeypatch, ["Hola, ¿en qué te ayudo?"], texto="Hola")
    assert guion.tools and set(guion.tools[0]) <= set(TOOLS_RECEPCION)
    [(rol,)] = await _sql(
        tid, "select i.role from conversations c join agent_instances i on i.id = c.active_agent_instance_id "
        "where c.id = :c", c=conv,
    )
    assert rol == "core"

    # Otro especialista vuelve a entrar y nace por defecto.
    r = await app_client.patch(f"/api/v1/admin/agents/{aid}", headers=h, json={"status": "active"})
    assert r.status_code == 200, r.text
    r = await app_client.post(_agentes(cid), headers=h, json={"agent_id": aid})
    assert r.status_code == 201 and r.json()["is_default"] is True, r.text


async def test_con_otro_especialista_aunque_este_deshabilitado_hay_que_elegir_por_defecto(app_client) -> None:
    tid, cid = await _negocio_sin_especialistas()
    h = await _dueno(app_client, tid)
    primero = (await _publicar(app_client, h, cid))["agent_id"]
    segundo = (await _publicar(app_client, h, cid, plantilla="ventas"))["agent_id"]
    instancias = await _instancias(app_client, h, cid)
    defecto, otro = instancias[primero], instancias[segundo]
    core = next(i for i in instancias.values() if i["role"] == "core")
    assert defecto["is_default"] and not otro["is_default"]

    r = await app_client.patch(_agentes(cid, otro["id"]), headers=h, json={"enabled": False})
    assert r.status_code == 200, r.text
    assert _codigo(await app_client.delete(_agentes(cid, defecto["id"]), headers=h)) == (409, "default_required")
    # Quitado el otro, el por defecto es el único: se quita, pero no se deshabilita. El Coordinador, nunca.
    assert (await app_client.delete(_agentes(cid, otro["id"]), headers=h)).status_code == 204
    r = await app_client.patch(_agentes(cid, defecto["id"]), headers=h, json={"enabled": False})
    assert _codigo(r) == (409, "default_disabled")
    assert (await app_client.delete(_agentes(cid, defecto["id"]), headers=h)).status_code == 204
    assert _codigo(await app_client.delete(_agentes(cid, core["id"]), headers=h)) == (409, "core_required")
    assert _codigo(await _archivar(app_client, h, core["agent_id"])) == (409, "agent_reserved")


async def test_habilitar_un_especialista_sin_otro_por_defecto_lo_vuelve_por_defecto(app_client) -> None:
    """Quitar al único, agregar otro deshabilitado y habilitarlo dejaba la conexión sin por defecto (build 422)."""
    tid, cid = await _negocio_sin_especialistas()
    h = await _dueno(app_client, tid)
    aid = (await _publicar(app_client, h, cid))["agent_id"]
    unico = (await _instancias(app_client, h, cid))[aid]
    assert (await app_client.delete(_agentes(cid, unico["id"]), headers=h)).status_code == 204
    r = await app_client.post(_agentes(cid), headers=h, json={"agent_id": aid, "enabled": False})
    assert r.status_code == 201 and r.json()["is_default"] is False, r.text
    r = await app_client.patch(_agentes(cid, r.json()["id"]), headers=h, json={"enabled": True})
    assert r.status_code == 200 and (r.json()["enabled"], r.json()["is_default"]) == (True, True), r.text
    await _construir(app_client, h, cid)
