"""Filtrar clientes por `webchat` trae los del chat web (canal `web`): panel#203 y apk#224.

El cliente del chat web se guarda con `channel = "web"`, pero el panel y la APK ya publicadas filtran con el id del
tipo de conexión (`webchat`). `_consulta` aplica el alias antes de comparar, así la lista, los contadores y la
exportación (que pasan todas por ella) devuelven lo mismo con `web` y con `webchat`.
"""

from __future__ import annotations

import asyncio
import uuid

from core.api.routers.leads import _canal_del_filtro, _consulta


def _sql(channel: str | None) -> str:
    consulta = asyncio.run(
        _consulta(uuid.uuid4(), enabled=set(), q=None, channel=channel, connection_id=None, filtro=None)
    )
    return str(consulta.compile(compile_kwargs={"literal_binds": True}))


def test_webchat_es_alias_del_canal_web() -> None:
    assert _canal_del_filtro("webchat") == "web"


def test_los_demas_canales_no_cambian() -> None:
    for canal in ("web", "whatsapp", "instagram", "messenger", "telegram", "email"):
        assert _canal_del_filtro(canal) == canal


def test_la_consulta_con_webchat_filtra_por_web() -> None:
    assert "customers.channel = 'web'" in _sql("webchat")
    assert "'webchat'" not in _sql("webchat")


def test_la_consulta_sin_canal_no_filtra_por_canal() -> None:
    assert "customers.channel = " not in _sql(None)
