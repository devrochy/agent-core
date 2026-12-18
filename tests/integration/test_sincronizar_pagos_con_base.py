"""Cuando el dueño cambia sus pagos, el agente en vivo se entera sin esperar a que publique (ADR-0220).

Con base real: un agente de Ventas ya publicado solo con `tomar_pedido`; el negocio agrega una transferencia y la
sincronización publica `comprobar_transferencia`. Si el dueño tiene cambios sin publicar, solo se corrige el borrador.
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from test_normalizar_superpoderes_de_pago_con_base import (
    _agente_viejo,
    _ids,
    _proceso,  # noqa: F401  (fixture autouse del módulo: sincroniza los packs y activa los plugins)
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

SOLO_PEDIDO = {"pack_commerce.tomar_pedido"}
CON_TRANSFERENCIA = SOLO_PEDIDO | {"pack_commerce.comprobar_transferencia"}


async def _agregar_transferencia(tid: uuid.UUID) -> None:
    from core.payments import tipos_servicio as svc
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await svc.crear(
            "transferencia",
            "Cuenta de prueba",
            {"entity": "Banco de prueba", "accountNumber": "0000", "proof_required": True, "ocr_enabled": False},
        )


async def test_agregar_una_transferencia_publica_comprobar_transferencia(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.agents.sincronizar_pagos import sincronizar_negocio, sincronizar_tras_cambio_de_pagos

    tid, aid, _cid = await _agente_viejo(monkeypatch)
    await sincronizar_negocio(tid, aplicar=True, publicar=True)  # lo de antes de la fase 3, ya al día
    assert await _ids(tid, aid, "agent_versions") == SOLO_PEDIDO

    await _agregar_transferencia(tid)
    await sincronizar_tras_cambio_de_pagos(tid)

    assert await _ids(tid, aid, "agent_drafts") == CON_TRANSFERENCIA
    assert await _ids(tid, aid, "agent_versions") == CON_TRANSFERENCIA  # el agente en vivo ya la tiene


async def test_con_cambios_del_dueno_sin_publicar_solo_se_corrige_el_borrador(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.agents import versiones
    from core.agents.sincronizar_pagos import sincronizar_negocio, sincronizar_tras_cambio_de_pagos
    from core.kernel.procedures import catalogo_de_acciones
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    tid, aid, _cid = await _agente_viejo(monkeypatch)
    await sincronizar_negocio(tid, aplicar=True, publicar=True)
    catalogo = catalogo_de_acciones(plugin_manager.list_modules())
    async with tenant_scope(tid):
        borrador = await versiones.obtener_borrador(tid, aid)
        contenido: dict[str, Any] = dict(borrador.content)
        contenido["persona"] = {**dict(contenido.get("persona") or {}), "maxLength": 321}  # cambio del dueño
        await versiones.guardar_borrador(tid, aid, contenido, borrador.lock_version, catalogo=catalogo, actor=None)

    await _agregar_transferencia(tid)
    await sincronizar_tras_cambio_de_pagos(tid)

    assert await _ids(tid, aid, "agent_drafts") == CON_TRANSFERENCIA
    assert await _ids(tid, aid, "agent_versions") == SOLO_PEDIDO  # no se publica trabajo a medias
    versiones_n = await _sql(tid, "select count(*) from agent_versions where agent_id = :a", a=aid)
    assert versiones_n[0][0] == 2  # la inicial «vieja» y la de poner al día; nada más


async def test_sin_permiso_de_publicar_solo_se_corrige_el_borrador(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.agents.sincronizar_pagos import sincronizar_negocio, sincronizar_tras_cambio_de_pagos

    tid, aid, _cid = await _agente_viejo(monkeypatch)
    await sincronizar_negocio(tid, aplicar=True, publicar=True)

    await _agregar_transferencia(tid)
    await sincronizar_tras_cambio_de_pagos(tid, puede_publicar=False)  # quien cambió los pagos no publica

    assert await _ids(tid, aid, "agent_drafts") == CON_TRANSFERENCIA
    assert await _ids(tid, aid, "agent_versions") == SOLO_PEDIDO
