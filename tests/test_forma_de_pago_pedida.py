"""El agente no cambia la forma de pago que pidió el cliente sin decírselo (`pack_commerce.pago_pedido`)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

EFECTIVO, TRANSFERENCIA, EN_LINEA = "efectivo_contraentrega", "transferencia", "pago_en_linea"
C, A = "inbound", "outbound"


async def _resolver(monkeypatch: Any, mensajes: list[tuple[str, str]], valor: str, activos: list[str]) -> Any:
    from pack_commerce import formas_de_pago, pago_pedido, procedimientos

    async def _activos(_agent: Any) -> list[str]:
        return activos

    async def _mensajes(_conversation_id: Any) -> list[tuple[str, str]]:
        return mensajes

    monkeypatch.setattr(formas_de_pago, "metodos_ofrecidos", _activos)
    monkeypatch.setattr(pago_pedido, "mensajes_recientes", _mensajes)
    return await procedimientos.metodo_de_pago(valor, SimpleNamespace(agent_id=None, conversation_id=uuid.uuid4()), {})


@pytest.mark.asyncio
async def test_pidio_transferencia_inactiva_y_no_se_le_guarda_efectivo(monkeypatch: Any) -> None:
    r = await _resolver(monkeypatch, [(A, "¿Cómo pagas?"), (C, "Por transferencia, soy Ana")], EFECTIVO, [EFECTIVO])
    assert not r.ok
    assert "pidió transferencia" in r.error and "solo: contra entrega" in r.error and "espera a que elija" in r.error
    assert len(r.error) <= 300  # el motor lo recorta ahí


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mensajes",
    [
        [(C, "Quiero una torta")],
        [(C, "Por transferencia"), (A, "No tenemos transferencia, solo efectivo contra entrega. ¿Te sirve?"), (C, "sí")],
        [(C, "¿Reciben transferencia?"), (A, "No por ahora."), (C, "Entonces en efectivo")],
        [(C, "transferencia o efectivo, lo que sea")],
    ],
)
async def test_se_guarda_si_no_pidio_otra_o_ya_eligio(monkeypatch: Any, mensajes: list[tuple[str, str]]) -> None:
    assert (await _resolver(monkeypatch, mensajes, EFECTIVO, [EFECTIVO])).ok


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mensajes",
    [
        # Contestó otra cosa y nadie le dijo que no hay transferencia.
        [(C, "Por transferencia"), (A, "¿Cuál es tu dirección?"), (C, "Calle 10 # 20-30")],
        # Se lo dijeron, pero todavía no contesta.
        [(C, "Por transferencia"), (A, "Solo recibimos efectivo.")],
        # Lo dijo antes de que el cliente lo pidiera.
        [(A, "Recibimos efectivo."), (C, "No tengo efectivo, te hago una transferencia")],
    ],
)
async def test_se_frena_hasta_que_lo_sepa_y_conteste(monkeypatch: Any, mensajes: list[tuple[str, str]]) -> None:
    assert not (await _resolver(monkeypatch, mensajes, EFECTIVO, [EFECTIVO])).ok


@pytest.mark.asyncio
async def test_una_billetera_sirve_para_el_pago_en_linea(monkeypatch: Any) -> None:
    assert (await _resolver(monkeypatch, [(C, "Pago con Nequi")], EN_LINEA, [EFECTIVO, EN_LINEA])).ok
    assert not (await _resolver(monkeypatch, [(C, "Pago con Nequi")], EFECTIVO, [EFECTIVO])).ok


@pytest.mark.asyncio
async def test_sin_poder_leer_los_mensajes_no_se_frena_el_pedido(monkeypatch: Any) -> None:
    from pack_commerce import pago_pedido

    async def _falla(_conversation_id: Any) -> list[tuple[str, str]]:
        raise RuntimeError("base caída")

    monkeypatch.setattr(pago_pedido, "mensajes_recientes", _falla)
    assert await pago_pedido.cambiada_sin_aviso(uuid.uuid4(), EFECTIVO, [EFECTIVO]) is None


@pytest.mark.parametrize(
    ("texto", "formas"),
    [
        ("¿No aceptan TRANSFERENCIA?", {TRANSFERENCIA}),
        ("no tengo efectivo", set()),
        ("no puedo pagar en efectivo", set()),
        ("no tengo problema, por transferencia", {TRANSFERENCIA}),
        ("con tarjeta de crédito", {EN_LINEA}),
        ("una tarjeta de cumpleaños", set()),
        ("pago contraentrega", {EFECTIVO}),
        ("pago en línea", {EN_LINEA}),
    ],
)
def test_formas_nombradas(texto: str, formas: set[str]) -> None:
    from pack_commerce.pago_pedido import formas_nombradas

    assert formas_nombradas(texto) == formas
