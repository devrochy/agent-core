"""SPEC-48, HU-COM-21 · formas de pago del agente de Ventas (resolver y referencia).

Lo que el agente ofrece sale de los tipos de pago del negocio (ADR-0220, `test_formas_de_pago_desde_tipos.py`).
- Una config de Comercio guardada con los campos viejos de formas y cuentas sigue cargando (se ignoran).
- La referencia del turno lleva solo ids y si/no: nunca cuentas ni instrucciones.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from pack_commerce import formas_de_pago as fp
from pack_commerce.config import CRMConfig

CUENTA_VIEJA = {"entity": "Bancolombia", "accountNumber": "123-456789-01"}


def test_ultimos_4_solo_deja_digitos() -> None:
    assert fp.ultimos_4("123-456789-01") == "8901"


def test_una_config_vieja_con_los_campos_retirados_sigue_cargando() -> None:
    """HU-PAG-08: las formas y las cuentas viven en los tipos del negocio; lo que una config guardada aún trae
    de antes se ignora al leer (no falla ni queda en el modelo)."""
    vieja = {
        "order_prefix": "AB",
        "payment_forms": [{"method": "efectivo_contraentrega", "enabled": False}],
        "transfer_accounts": [CUENTA_VIEJA, "basura"],
        "transfer_proof_required": False,
        "transfer_ocr_enabled": True,
    }
    config = CRMConfig.model_validate(vieja)
    assert config.order_prefix == "AB"
    assert not {"payment_forms", "transfer_accounts", "transfer_proof_required", "transfer_ocr_enabled"} & set(CRMConfig.model_fields)


def test_las_formas_y_cuentas_ya_no_son_config_del_agente() -> None:
    from pack_commerce.module import CRMModule

    campos = set(CRMModule.config_agente.model_fields)
    assert not {"payment_forms", "transfer_accounts", "transfer_proof_required", "transfer_ocr_enabled"} & campos


# ------------------------------------------------------------------ resolver y referencia
@pytest.mark.asyncio
async def test_resolver_solo_acepta_formas_activas(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_commerce import procedimientos

    async def _activos(_agent):  # type: ignore[no-untyped-def]
        return ["efectivo_contraentrega"]

    async def _online() -> bool:
        return True

    monkeypatch.setattr(fp, "metodos_ofrecidos", _activos)
    monkeypatch.setattr(procedimientos, "_pago_en_linea_disponible", _online)
    ctx = SimpleNamespace(agent_id=uuid.uuid4())
    assert (await procedimientos.metodo_de_pago("efectivo_contraentrega", ctx, {})).ok
    rechazo = await procedimientos.metodo_de_pago("transferencia", ctx, {})
    assert not rechazo.ok and "contra entrega" in (rechazo.error or "")


@pytest.mark.asyncio
async def test_resolver_sin_proveedor_explica_el_pago_en_linea(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_commerce import procedimientos

    async def _activos(_agent):  # type: ignore[no-untyped-def]
        return ["efectivo_contraentrega"]

    async def _online() -> bool:
        return False

    monkeypatch.setattr(fp, "metodos_ofrecidos", _activos)
    monkeypatch.setattr(procedimientos, "_pago_en_linea_disponible", _online)
    rechazo = await procedimientos.metodo_de_pago("pago_en_linea", SimpleNamespace(agent_id=None), {})
    assert not rechazo.ok and "no está disponible" in (rechazo.error or "")


@pytest.mark.asyncio
async def test_sin_un_tipo_de_transferencia_el_resolver_la_rechaza(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """ADR-0220: ya no hay «sin configurar → como antes»: un método solo se acepta si hay un tipo activo que lo cubra."""
    from pack_commerce import procedimientos

    async def _solo_contra_entrega(_agent):  # type: ignore[no-untyped-def]
        return ["efectivo_contraentrega"]

    async def _online() -> bool:
        return False

    monkeypatch.setattr(fp, "metodos_ofrecidos", _solo_contra_entrega)
    monkeypatch.setattr(procedimientos, "_pago_en_linea_disponible", _online)
    ctx = SimpleNamespace(agent_id=uuid.uuid4())
    assert not (await procedimientos.metodo_de_pago("transferencia", ctx, {})).ok
    assert not (await procedimientos.metodo_de_pago("pago_en_linea", ctx, {})).ok


@pytest.mark.asyncio
async def test_referencia_lleva_solo_ids_y_si_no(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_commerce import skills

    from core.orchestrator.referencias import renderizar
    from core.shared import release_vigente

    async def _activos(_agent):  # type: ignore[no-untyped-def]
        return ["efectivo_contraentrega", "transferencia"]

    async def _solo_contra_entrega(_agent):  # type: ignore[no-untyped-def]
        return ["efectivo_contraentrega"]

    monkeypatch.setattr(release_vigente, "agente_del_turno", lambda: SimpleNamespace(agent_id=uuid.uuid4()))
    # Sin selección guardada la línea sale igual, con los tipos activos y completos del negocio.
    monkeypatch.setattr(fp, "metodos_ofrecidos", _solo_contra_entrega)
    [ref] = await skills._referencia_de_formas()
    assert renderizar(ref) == "- formas_de_pago: efectivo_contraentrega=si, transferencia=no, pago_en_linea=no"
    monkeypatch.setattr(fp, "metodos_ofrecidos", _activos)
    [ref] = await skills._referencia_de_formas()
    linea = renderizar(ref)
    assert linea == "- formas_de_pago: efectivo_contraentrega=si, transferencia=si, pago_en_linea=no"
    monkeypatch.setattr(release_vigente, "agente_del_turno", lambda: None)
    assert await skills._referencia_de_formas() == []
