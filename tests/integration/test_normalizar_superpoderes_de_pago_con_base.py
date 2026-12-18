"""Fase 3 de «Lo que sabe» · el script que normaliza los superpoderes de pago de los agentes ya publicados.

Un agente «viejo» tiene los tres superpoderes de Ventas en su borrador y en su versión publicada, aunque el negocio
solo cobra contra entrega. El script:

- en dry-run no escribe nada;
- con `--apply` corrige el borrador (sin publicar);
- con `--apply --publicar` publica una versión nueva en las conexiones donde el agente ya está;
- NO publica si el dueño tiene cambios sin publicar en el borrador;
- es idempotente.

Sin LLM ni red.
"""

from __future__ import annotations

import importlib.util
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

PACKS = ["pack_commerce", "pack_calendar"]
RUTA = Path(__file__).parent.parent.parent / "scripts" / "normalizar_superpoderes_de_pago.py"
TRES = {
    "pack_commerce.tomar_pedido",
    "pack_commerce.pago_en_linea",
    "pack_commerce.comprobar_transferencia",
}
FRASES = ["Quiero hacer un pedido", "me interesa comprar algo", "necesito cotizar"]


def _script() -> Any:
    spec = importlib.util.spec_from_file_location("normalizar_superpoderes_de_pago", RUTA)
    assert spec is not None and spec.loader is not None
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def _modules() -> list[Any]:
    from core.plugin_manager import plugin_manager

    return plugin_manager.scan()


async def _sql(tid: uuid.UUID | None, sql: str, **params: Any) -> list[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            resultado = await session.execute(text(sql), params)
            return list(resultado.all()) if getattr(resultado, "returns_rows", False) else []


@pytest.fixture(scope="module", autouse=True)
async def _proceso() -> None:
    from core.plugin_manager import plugin_manager
    from core.releases.packs import sync_packs

    reporte = await sync_packs(_modules())
    assert not reporte.fallo, reporte
    await plugin_manager.sync_registry()
    await plugin_manager.activate_all_configured()


async def _agente_viejo(monkeypatch: pytest.MonkeyPatch) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Un negocio solo con contra entrega y un agente de Ventas publicado con los tres superpoderes (como antes)."""
    from _habilidades import onboard_tenant
    from release_de_prueba import release_inicial

    from core.agents import editor, versiones
    from core.kernel.procedures import catalogo_de_acciones
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    slug = f"norm-{uuid.uuid4().hex[:8]}"
    tid, _ = await onboard_tenant(
        name=f"Norm {slug}", slug=slug, packs=PACKS, sembrar_ejemplos=False, plan="premium"
    )
    cid = uuid.uuid4()
    await _sql(
        tid,
        "insert into channel_connections (id, tenant_id, channel, provider, external_id, type_id) "
        "values (:id, :t, 'instagram', 'meta', :ext, 'instagram_meta')",
        id=cid,
        t=tid,
        ext=f"ig-{uuid.uuid4().hex[:10]}",
    )
    reporte = await release_inicial(tid, _modules())
    assert not reporte.fallo, reporte.errores

    catalogo = catalogo_de_acciones(plugin_manager.list_modules())
    async with tenant_scope(tid):
        agente, borrador, _avisos, _hab = await editor.crear_desde_plantilla(
            tid, "ventas", nombre="Ventas vieja", catalogo=catalogo, actor=None
        )
        contenido = dict(borrador.content)
        contenido["procedures"] = [
            {**r, "overrides": {"examples": FRASES}} for r in contenido["procedures"]
        ]
        await versiones.guardar_borrador(
            tid, agente.id, contenido, borrador.lock_version, catalogo=catalogo, actor=None
        )

        # Como era antes de la fase 3: publicar no corregía nada.
        async def _igual(_t: Any, _a: Any, contenido: Any, _h: Any) -> Any:
            return dict(contenido)

        monkeypatch.setattr(editor, "derivar_superpoderes_de_pago", _igual)
        borrador = await versiones.obtener_borrador(tid, agente.id)
        await editor.publicar_en_conexiones(
            tid,
            agente.id,
            [cid],
            catalogo=catalogo,
            admin_id=None,
            actor="test",
            lock_version=borrador.lock_version,
            notes="viejo",
        )
        monkeypatch.undo()
    return tid, agente.id, cid


async def _ids(tid: uuid.UUID, aid: uuid.UUID, tabla: str) -> set[str]:
    """Los ids de superpoder del borrador (una fila por agente) o de la última versión publicada."""
    orden = "" if tabla == "agent_drafts" else "order by version desc "
    filas = await _sql(
        tid,
        f"select jsonb_path_query_array(content, '$.procedures[*].id') from {tabla} where agent_id = :a {orden}limit 1",
        a=aid,
    )
    return set(filas[0][0])


async def test_dry_run_no_escribe_y_apply_corrige_el_borrador_sin_publicar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid, aid, _cid = await _agente_viejo(monkeypatch)
    s = _script()
    assert await _ids(tid, aid, "agent_drafts") == TRES

    seco = await s._normalizar_negocio(tid, aplicar=False, publicar=False)
    [agente] = seco["agentes"]
    assert agente["borrador"]["agrega"] == []
    assert set(agente["borrador"]["quita"]) == TRES - {"pack_commerce.tomar_pedido"}
    assert agente["publicada"] == agente["borrador"]
    assert await _ids(tid, aid, "agent_drafts") == TRES  # nada se escribió

    await s._normalizar_negocio(tid, aplicar=True, publicar=False)
    assert await _ids(tid, aid, "agent_drafts") == {"pack_commerce.tomar_pedido"}
    assert await _ids(tid, aid, "agent_versions") == TRES  # la versión publicada sigue igual
    auditoria = await _sql(
        tid,
        "select count(*) from audit_log where action = 'agent.superpoderes_de_pago_normalizados'",
    )
    assert auditoria[0][0] == 1


async def test_con_publicar_saca_una_version_nueva_y_es_idempotente(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid, aid, _cid = await _agente_viejo(monkeypatch)
    s = _script()

    resumen = await s._normalizar_negocio(tid, aplicar=True, publicar=True)
    assert resumen["agentes"][0]["publicar"].startswith("publicada v2 en 1 conexión")
    assert await _ids(tid, aid, "agent_versions") == {"pack_commerce.tomar_pedido"}

    otra = await s._normalizar_negocio(tid, aplicar=True, publicar=True)
    assert otra["agentes"] == []  # idempotente: ya no hay nada que corregir


async def test_no_publica_si_el_dueno_tiene_cambios_sin_publicar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.agents import versiones
    from core.kernel.procedures import catalogo_de_acciones
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    tid, aid, _cid = await _agente_viejo(monkeypatch)
    s = _script()
    catalogo = catalogo_de_acciones(plugin_manager.list_modules())
    async with tenant_scope(tid):
        borrador = await versiones.obtener_borrador(tid, aid)
        contenido = dict(borrador.content)
        contenido["persona"] = {
            **dict(contenido.get("persona") or {}),
            "maxLength": 321,
        }  # un cambio del dueño
        await versiones.guardar_borrador(
            tid, aid, contenido, borrador.lock_version, catalogo=catalogo, actor=None
        )

    resumen = await s._normalizar_negocio(tid, aplicar=True, publicar=True)
    assert resumen["agentes"][0]["publicar"].startswith(
        "omitida: el borrador tiene cambios del dueño"
    )
    assert await _ids(tid, aid, "agent_drafts") == {
        "pack_commerce.tomar_pedido"
    }  # el borrador sí se corrigió
    assert await _ids(tid, aid, "agent_versions") == TRES  # y lo publicado no se tocó
