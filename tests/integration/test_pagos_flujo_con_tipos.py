"""HU-QA-24: el cobro sigue su camino aunque el dueño cambie los tipos de pago (ADR-0220).

Un link ya enviado se paga horas después: apagar o borrar el tipo de pago en línea NO puede dejar un pago aprobado sin
confirmar (el webhook procesa por la transacción, no por los tipos activos). En cambio, un tipo apagado no ofrece cobros
nuevos. Cobranza sin agente resuelve la cuenta por el tipo predeterminado.
"""

from __future__ import annotations

import hashlib
import os
import uuid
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


async def _sql(tid: uuid.UUID, sql: str, **params: Any) -> list[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            resultado = await session.execute(text(sql), params)
            return list(resultado.all()) if getattr(resultado, "returns_rows", False) else []


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


def _evento(link_id: str, *, secreto: str, centavos: int = 5_000_000) -> dict[str, Any]:
    data = {"transaction": {"id": "tx-1", "status": "APPROVED", "amount_in_cents": centavos,
                            "payment_link_id": link_id, "reference": "OC-1"}}
    props = ["transaction.id", "transaction.status", "transaction.amount_in_cents"]
    timestamp = 1_700_000_000
    concatenado = "tx-1" + "APPROVED" + str(centavos) + str(timestamp) + secreto
    return {"event": "transaction.updated", "data": data, "timestamp": timestamp,
            "signature": {"properties": props, "checksum": hashlib.sha256(concatenado.encode()).hexdigest()}}


async def _negocio_con_link_pendiente() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]:
    """(tenant, cuenta, tipo en línea, link) con una transacción pendiente de 50.000."""
    from _habilidades import onboard_tenant
    from _tipos_de_pago import registrar_pago_en_linea
    from pack_payments.cuentas import crear_cuenta

    from core.shared.tenant import tenant_scope

    slug = uniq("qa24")
    tid, _ = await onboard_tenant(name=f"Q {slug}", slug=slug, packs=[], sembrar_ejemplos=False, plan="premium")
    async with tenant_scope(tid):
        cuenta = await crear_cuenta(nombre="Principal", public_key="pub_test_q", private_key="prv_test_q", events_secret="sec_q")
        tipo = await registrar_pago_en_linea()
    link = f"link-{uuid.uuid4().hex[:8]}"
    await _sql(
        tid,
        "insert into pack_payments_transactions (id, tenant_id, reference, provider, provider_reference, status, "
        "amount, currency, idempotency_key, cuenta_id) values (:i, :t, 'OC-1', 'wompi', :l, 'pendiente', 50000, "
        "'COP', :k, :c)",
        i=uuid.uuid4(), t=tid, l=link, k=uuid.uuid4().hex, c=cuenta.id,
    )
    return tid, cuenta.id, tipo, link


async def _estado(tid: uuid.UUID, link: str) -> str:
    ((estado,),) = await _sql(tid, "select status from pack_payments_transactions where provider_reference = :l", l=link)
    return estado


async def test_el_webhook_tardio_confirma_aunque_el_tipo_este_apagado() -> None:
    from pack_payments.module import procesar_evento_de_wompi

    from core.payments import capacidad_de_pagos, tipos_servicio
    from core.shared.tenant import tenant_scope

    tid, cuenta, tipo, link = await _negocio_con_link_pendiente()
    async with tenant_scope(tid):
        assert await capacidad_de_pagos() is not None  # con el tipo encendido el negocio puede cobrar
        await tipos_servicio.actualizar(tipo, enabled=False)
        assert await capacidad_de_pagos() is None  # apagado: no hay cobros nuevos
        assert await procesar_evento_de_wompi(_evento(link, secreto="sec_q"), cuenta_id=cuenta) == "aplicado"
    assert await _estado(tid, link) == "aprobado"


async def test_el_webhook_tardio_confirma_aunque_el_tipo_se_haya_borrado() -> None:
    from pack_payments.module import procesar_evento_de_wompi

    from core.payments import tipos_servicio
    from core.shared.tenant import tenant_scope

    tid, cuenta, tipo, link = await _negocio_con_link_pendiente()
    async with tenant_scope(tid):
        await tipos_servicio.borrar(tipo)
        assert [t.kind for t in await tipos_servicio.listar()] == ["contra_entrega"]
        assert await procesar_evento_de_wompi(_evento(link, secreto="sec_q"), cuenta_id=cuenta) == "aplicado"
    assert await _estado(tid, link) == "aprobado"


async def _reenviado_por_la_plataforma(tid: uuid.UUID, payload: dict[str, Any]) -> str | None:
    """Lo que hace `core.billing.enrutador.reenviar_al_negocio` con un evento de la cuenta compartida."""
    from core.payments import payment_registry, procesar_evento
    from core.payments.tipos_servicio import asegurar_capacidad
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await asegurar_capacidad()
        capacidad = payment_registry.capability_for(None)
        assert capacidad is not None
        return await procesar_evento(capacidad, payload)


async def test_la_cuenta_compartida_confirma_el_pago_de_un_link_creado_con_una_cuenta_del_tipo() -> None:
    """El reenvío de la plataforma no trae `cuenta_id` en la URL: la cuenta sale de la transacción del link."""
    tid, _cuenta, _tipo, link = await _negocio_con_link_pendiente()
    assert await _reenviado_por_la_plataforma(tid, _evento(link, secreto="sec_q")) == "aplicado"
    assert await _estado(tid, link) == "aprobado"


async def test_la_cuenta_compartida_no_confirma_con_la_firma_de_otra_cuenta() -> None:
    tid, _cuenta, _tipo, link = await _negocio_con_link_pendiente()
    assert await _reenviado_por_la_plataforma(tid, _evento(link, secreto="otro_secreto")) == "firma_invalida"
    assert await _estado(tid, link) == "pendiente"


async def test_la_cuenta_compartida_sin_transaccion_no_confirma_nada() -> None:
    tid, _cuenta, _tipo, link = await _negocio_con_link_pendiente()
    assert await _reenviado_por_la_plataforma(tid, _evento("link-que-no-existe", secreto="sec_q")) in {
        "sin_transaccion",
        "sin_config",
    }
    assert await _estado(tid, link) == "pendiente"


async def test_cobranza_sin_agente_cobra_con_la_cuenta_del_tipo_predeterminado() -> None:
    from pack_payments.cuentas import config_de_cobro

    from core.shared.tenant import tenant_scope

    tid, cuenta, _tipo, _link = await _negocio_con_link_pendiente()
    async with tenant_scope(tid):
        _config, resuelta = await config_de_cobro(agent_id=None)
    assert resuelta == cuenta
