"""#709: eliminar una agenda pasando sus citas a otra con una cita a la misma hora responde 409, no 500."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pack_calendar import admin_api
from pack_calendar.admin_api import CalendarDelete, delete_calendar
from sqlalchemy.exc import IntegrityError

from core.api.errors import ApiError

TENANT = uuid.uuid4()
ORIGEN = uuid.uuid4()
DESTINO = uuid.uuid4()


class _Resultado:
    def first(self) -> tuple[uuid.UUID]:
        return (uuid.uuid4(),)  # hay citas futuras en el origen


class _Sesion:
    def __init__(self, falla_en_update: Exception | None) -> None:
        self.falla = falla_en_update
        self.updates = 0

    async def execute(self, stmt: object) -> _Resultado:
        if type(stmt).__name__ == "Update":
            self.updates += 1
            if self.falla is not None:
                raise self.falla
        return _Resultado()


def _preparar(monkeypatch: pytest.MonkeyPatch, sesion: _Sesion, choques: list[str]) -> None:
    lista = [SimpleNamespace(id=ORIGEN, is_default=False), SimpleNamespace(id=DESTINO, is_default=True)]
    monkeypatch.setattr(admin_api, "_config_y_agendas", AsyncMock(return_value=(None, lista)))
    monkeypatch.setattr(admin_api, "_citas_que_chocan", AsyncMock(return_value=choques))

    @asynccontextmanager
    async def _get_session():
        yield sesion

    monkeypatch.setattr(admin_api, "get_session", _get_session)


async def _borrar() -> object:
    principal = SimpleNamespace(tenant_id=TENANT)
    return await delete_calendar(ORIGEN, principal, CalendarDelete(move_to=DESTINO))  # type: ignore[arg-type]


async def test_choque_detectado_responde_409_y_no_mueve_nada(monkeypatch: pytest.MonkeyPatch) -> None:
    sesion = _Sesion(None)
    _preparar(monkeypatch, sesion, ["10/12 09:00"])
    with pytest.raises(ApiError) as exc:
        await _borrar()
    assert exc.value.status_code == 409 and exc.value.code == "citas_en_conflicto"
    assert "10/12 09:00" in str(exc.value.message)
    assert sesion.updates == 0


async def test_carrera_en_la_base_tambien_es_409(monkeypatch: pytest.MonkeyPatch) -> None:
    solape = IntegrityError("update", {}, Exception("violates exclusion constraint ex_pack_calendar_appointments_sin_solape"))
    _preparar(monkeypatch, _Sesion(solape), [])
    with pytest.raises(ApiError) as exc:
        await _borrar()
    assert exc.value.status_code == 409 and exc.value.code == "citas_en_conflicto"
