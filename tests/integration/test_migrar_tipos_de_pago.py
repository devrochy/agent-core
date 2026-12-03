"""Job de migración de datos a tipos de pago contra la BD real (ADR-0220, HU-PAG-04).

Un negocio con dos agentes de Ventas (cuentas y formas distintas) y uno con Pagos: el dry-run no escribe, `--apply` crea
los tipos y las selecciones, y correrlo otra vez no cambia nada.
"""

from __future__ import annotations

import importlib.util
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
from _api_helpers import uniq
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

BANCO = {"entity": "Bancolombia", "accountType": "Ahorros", "accountNumber": "123", "holderName": "Ana", "holderDocument": ""}
NEQUI = {"entity": "Nequi", "accountNumber": "300"}


def _job() -> Any:
    ruta = Path(__file__).resolve().parents[2] / "scripts" / "migrar_tipos_de_pago.py"
    spec = importlib.util.spec_from_file_location("migrar_tipos_de_pago", ruta)
    modulo = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(modulo)  # type: ignore[union-attr]
    return modulo


async def _agente(tid: uuid.UUID, packs: dict[str, dict[str, Any]]) -> uuid.UUID:
    from core.agents.instalaciones_agente import guardar_config_del_agente, instalar_en_agente
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    aid = uuid.uuid4()
    async with tenant_scope(tid):
        async with get_session() as session:
            await session.execute(
                text("insert into agents (id, tenant_id, key, kind, name) values (:a, :t, :k, 'specialist', 'Ventas')"),
                {"a": aid, "t": tid, "k": f"ventas_{uuid.uuid4().hex[:8]}"},
            )
        for pack, config in packs.items():
            await instalar_en_agente(tid, aid, pack, requiere_config=bool(config))
            if config:
                await guardar_config_del_agente(tid, aid, pack, config)
    return aid


async def _negocio_con_datos() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    from _habilidades import onboard_tenant
    from pack_payments.cuentas import crear_cuenta

    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    plugin_manager.scan()
    await plugin_manager.sync_registry()
    slug = uniq("mig")
    tid, _ = await onboard_tenant(name=f"M {slug}", slug=slug, packs=[], sembrar_ejemplos=False, plan="premium")
    async with tenant_scope(tid):
        cuenta = await crear_cuenta(nombre="Principal", public_key="pub_test_m", private_key="prv_test_m", events_secret="ev_m")
    ventas_a = await _agente(tid, {"pack_commerce": {"transfer_accounts": [BANCO]}, "pack_payments": {"cuenta_id": str(cuenta.id)}})
    ventas_b = await _agente(tid, {"pack_commerce": {"transfer_accounts": [NEQUI], "payment_forms": [
        {"method": "efectivo_contraentrega", "enabled": False}, {"method": "transferencia", "enabled": True}]}})
    return tid, ventas_a, ventas_b, cuenta.id


async def _sin_cobranza() -> None:
    return None


async def test_dry_run_no_escribe_y_apply_crea_tipos_y_selecciones_una_sola_vez(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.payments import tipos_servicio
    from core.shared.tenant import tenant_scope

    tid, a, b, cuenta = await _negocio_con_datos()
    job = _job()
    monkeypatch.setattr(job, "_cobranza", _sin_cobranza)

    plan = await job._migrar_negocio(tid, aplicar=False)
    assert {c["clave"] for c in plan["crear"]} == {"t:bancolombia|…123", "t:nequi|…300", f"o:{cuenta}"}
    async with tenant_scope(tid):
        assert [t.kind for t in await tipos_servicio.listar()] == ["contra_entrega"]  # el dry-run no escribió

    await job._migrar_negocio(tid, aplicar=True)
    async with tenant_scope(tid):
        tipos = await tipos_servicio.listar()
        por_nombre = {t.nombre: t for t in tipos}
        assert {t.kind for t in tipos} == {"contra_entrega", "transferencia", "pago_en_linea"}
        assert por_nombre["Pago en línea"].is_default and por_nombre["Pago en línea"].config["cuenta_id"] == str(cuenta)
        contra = next(t for t in tipos if t.kind == "contra_entrega")
        # A ofrecía contra entrega, su banco y su cuenta Wompi (no la de Nequi, que era de B): selección propia.
        assert set(await tipos_servicio.seleccion_de(a) or []) == {contra.id, por_nombre["Bancolombia"].id, por_nombre["Pago en línea"].id}
        sel_b = await tipos_servicio.seleccion_de(b)
        assert sel_b == [por_nombre["Nequi"].id]  # B apagó contra entrega y solo tenía Nequi

    antes = len(tipos)
    segunda = await job._migrar_negocio(tid, aplicar=True)
    assert segunda["crear"] == []
    async with tenant_scope(tid):
        assert len(await tipos_servicio.listar()) == antes


async def test_exige_el_respaldo_para_aplicar() -> None:
    import argparse

    job = _job()
    args = argparse.Namespace(apply=True, respaldo_confirmado=False, tenant=None)
    assert await job._main(args) == 2
