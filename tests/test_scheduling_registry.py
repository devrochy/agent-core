"""HU-INMO-06: el envoltorio del core compone la referencia y no deja pasar datos inválidos."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from core.scheduling import AgendaDelSolicitante, SchedulingError, SchedulingRegistry

INICIO = datetime(2027, 3, 15, 15, tzinfo=UTC)


class _Falsa:
    def __init__(self) -> None:
        self.llamadas: list[tuple[str, Any]] = []

    async def disponibilidad(self, admin_id, desde, hasta, duracion):  # type: ignore[no-untyped-def]
        return []

    async def reservar(self, **kw):  # type: ignore[no-untyped-def]
        self.llamadas.append(("reservar", kw))
        return {"estado": "reservada"}

    async def reagendar(self, referencia, inicio):  # type: ignore[no-untyped-def]
        self.llamadas.append(("reagendar", referencia))
        return {"estado": "reagendada"}

    async def cancelar(self, referencia):  # type: ignore[no-untyped-def]
        self.llamadas.append(("cancelar", referencia))
        return {"estado": "cancelada"}


async def test_compone_la_referencia_con_el_solicitante() -> None:
    cap = _Falsa()
    agenda = AgendaDelSolicitante("pack_inmobiliario", cap)  # type: ignore[arg-type]
    await agenda.reservar(
        customer_id=uuid.uuid4(), admin_id=None, inicio=INICIO, duracion=60,
        titulo="V", ref_local="visita:7", idempotency_key=" k ",
    )
    await agenda.reagendar("visita:7", INICIO)
    await agenda.cancelar("visita:7")
    assert cap.llamadas[0][1]["referencia"] == "pack_inmobiliario:visita:7"
    assert cap.llamadas[0][1]["idempotency_key"] == "pack_inmobiliario:k"
    assert [c[1] for c in cap.llamadas[1:]] == ["pack_inmobiliario:visita:7"] * 2


async def test_rechaza_datos_invalidos() -> None:
    agenda = AgendaDelSolicitante("pack_inmobiliario", _Falsa())  # type: ignore[arg-type]
    base: dict[str, Any] = dict(
        customer_id=uuid.uuid4(), admin_id=None, inicio=INICIO, duracion=60,
        titulo="V", ref_local="v:1", idempotency_key="k",
    )
    for cambio in ({"ref_local": " "}, {"duracion": 0}, {"idempotency_key": ""}, {"inicio": INICIO.replace(tzinfo=None)}):
        with pytest.raises(SchedulingError) as exc:
            await agenda.reservar(**{**base, **cambio})
        assert exc.value.code == "datos_invalidos"


async def test_sin_negocio_o_solicitante_invalido() -> None:
    registro = SchedulingRegistry()
    with pytest.raises(SchedulingError):
        await registro.para(solicitante="pack:malo")
    with pytest.raises(SchedulingError) as exc:
        await registro.para(solicitante="pack_inmobiliario")  # sin tenant_scope
    assert exc.value.code == "sin_negocio"
