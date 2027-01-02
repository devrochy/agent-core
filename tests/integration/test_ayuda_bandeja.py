"""HU-AYU-07 · preguntas de todos los negocios y cifras del mes, contra la base real (ADR-0240 §8 y §10)."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from _api_helpers import api_headers

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

CONSULTAS = "/api/v1/platform/ayuda/consultas"
RESUMEN = "/api/v1/platform/ayuda/resumen"


@pytest.fixture(autouse=True)
def _guia(monkeypatch):
    from core.ayuda import contenido
    from core.ayuda.buscador import Indice, Seccion
    from core.ayuda.selector import Selector

    indice = Indice([Seccion("guia/citas#a~2", "guia/citas", "a", "Guía", "Crear una cita", "usuario", "Pulsa.")])

    async def _vigente():
        return contenido.Contenido(7, indice, Selector(indice))

    monkeypatch.setattr(contenido, "vigente", _vigente)


async def _negocio() -> tuple[uuid.UUID, str]:
    from _habilidades import onboard_tenant

    slug = f"ay-{uuid.uuid4().hex[:8]}"
    return (await onboard_tenant(name=f"Ayuda {slug}", slug=slug, sembrar_ejemplos=False, plan="free"))[0], f"Ayuda {slug}"


async def _sembrar(tid: uuid.UUID, creada: datetime, **campos: Any) -> str:
    from core.db.models import AyudaConsulta
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    datos = {"resultado": "sin_respuesta", "pregunta": "¿y esto?", "respuesta": "r", "nivel": "usuario", "superficie": "panel", **campos}
    fila = AyudaConsulta(
        tenant_id=tid, admin_id=uuid.uuid4(), conversacion_id=uuid.uuid4(), idempotency_key=uuid.uuid4().hex, created_at=creada, **datos
    )
    async with tenant_scope(tid), get_session() as s:
        s.add(fila)
        await s.flush()
        return str(fila.id)


async def _mes_vacio() -> datetime:
    """La tabla no se puede limpiar y las cifras son de todos los negocios: un mes viejo que nadie haya usado."""
    from core.ayuda.bandeja import resumen

    for i in range(288):
        mes = datetime(2001 + i // 12, 1 + i % 12, 15, 10, tzinfo=UTC)
        r = await resumen(mes.date())
        if r.preguntas == r.fallidas == 0 and r.gasto_usd == 0:
            return mes
    raise AssertionError("no quedan meses libres en esta base")


async def _pagina(app_client, h, **params: Any) -> dict:
    r = await app_client.get(CONSULTAS, params=params, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


async def test_la_bandeja_junta_negocios_filtra_y_pagina(app_client):
    (uno, nombre_uno), (otro, nombre_otro) = await _negocio(), await _negocio()
    base = datetime.now(UTC)
    sin = await _sembrar(uno, base, ruta="/calendar", superficie="apk")
    mala = await _sembrar(
        otro,
        base + timedelta(milliseconds=1),
        pregunta="¿cómo agendo?",
        respuesta="Pulsa.",
        resultado="respondida",
        nivel="administrador",
        util=False,
        motivo_no_util="incompleta",
        secciones=["guia/citas#a", "guia/citas#a~2", "guia/vieja#b"],
        contenido_version=3,
    )
    vencida = await _sembrar(uno, base + timedelta(milliseconds=2), pregunta=None, respuesta=None)
    h = await api_headers(app_client, uno)  # el negocio activo no limita lo que ve el equipo

    items = {i["id"]: i for i in (await _pagina(app_client, h, limit=50))["items"]}
    assert {sin, mala, vencida} <= set(items)
    assert (items[sin]["tenant_name"], items[mala]["tenant_name"]) == (nombre_uno, nombre_otro)
    assert (items[sin]["nivel"], items[sin]["superficie"], items[sin]["ruta"]) == ("usuario", "apk", "/calendar")
    assert items[vencida]["pregunta"] is None and items[vencida]["respuesta"] is None
    assert "admin_id" not in items[sin]

    abierta = next(i for i in (await _pagina(app_client, h, util="false"))["items"] if i["id"] == mala)
    assert (abierta["pregunta"], abierta["respuesta"], abierta["motivo_no_util"]) == ("¿cómo agendo?", "Pulsa.", "incompleta")
    assert abierta["contenido_version"] == 3
    assert [(f["slug"], f["ancla"]) for f in abierta["fuentes"]] == [("guia/citas", "a"), ("guia/vieja", "b")]
    assert abierta["fuentes"][1]["titulo"] is None  # ya no está en la guía

    filtradas = (await _pagina(app_client, h, resultado="sin_respuesta", limit=50))["items"]
    assert {i["resultado"] for i in filtradas} == {"sin_respuesta"}
    assert {sin, vencida} <= {i["id"] for i in filtradas}

    vistas, cursor = [], None
    for _ in range(3):
        pagina = await _pagina(app_client, h, limit=1, **({"cursor": cursor} if cursor else {}))
        vistas += [i["id"] for i in pagina["items"]]
        cursor = pagina["next_cursor"]
    assert vistas == [vencida, mala, sin]


@pytest.mark.parametrize(
    "params",
    [
        {"cursor": "no-es"},
        {"cursor": "MjAyNy0wMS0wMXwx"},
        # 9999-12-31T23:59:59-10:00: no cabe en UTC.
        {"cursor": "OTk5OS0xMi0zMVQyMzo1OTo1OS0xMDowMHw2ZjFjMmEzYi00ZDVlLTRmNjAtOGE3Yi05YzBkMWUyZjNhNGI="},
    ],
)
async def test_cursor_invalido(app_client, params):
    h = await api_headers(app_client, (await _negocio())[0])
    r = await app_client.get(CONSULTAS, params=params, headers=h)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "cursor_invalido")


async def test_resumen_del_mes(app_client, monkeypatch):
    from core.config import get_settings

    (uno, _), (otro, _) = await _negocio(), await _negocio()
    h = await api_headers(app_client, uno)
    cuando = await _mes_vacio()
    mes = {"mes": f"{cuando:%Y-%m}"}
    monkeypatch.setattr(get_settings(), "ayuda_tope_usd_mensual", 10.0)
    vacio = (await app_client.get(RESUMEN, params=mes, headers=h)).json()
    assert (vacio["preguntas"], vacio["porcentaje_respondidas"], vacio["usd_por_mil"]) == (0, None, None)

    tokens = {"tokens_entrada": 1_000_000, "tokens_cache": 500_000, "tokens_salida": 100_000}  # 0,273 USD
    await _sembrar(uno, cuando, resultado="respondida", util=False, **tokens)
    await _sembrar(otro, cuando.replace(day=1, hour=0), resultado="respondida", pregunta=None, respuesta=None, **tokens)
    await _sembrar(otro, cuando, resultado="sin_respuesta")
    await _sembrar(otro, cuando, resultado="fuera_de_tema")
    await _sembrar(otro, cuando, resultado="error", **tokens)
    await _sembrar(otro, cuando, resultado="en_proceso")

    datos = (await app_client.get(RESUMEN, params=mes, headers=h)).json()
    assert datos == {
        "encendida": get_settings().ayuda_enabled,
        "mes": f"{cuando:%Y-%m}-01",
        "preguntas": 4,
        "respondidas": 2,
        "sin_respuesta": 1,
        "no_sirvieron": 1,
        "fallidas": 1,
        "porcentaje_respondidas": 50.0,
        "gasto_usd": 0.819,
        "tope_usd": 10.0,
        "usd_por_mil": 204.75,
    }
    actual = (await app_client.get(RESUMEN, headers=h)).json()
    assert actual["mes"] == f"{datetime.now(UTC):%Y-%m}-01"
    for malo in ("2027-13", "20\u0662\u0667-01"):
        assert (await app_client.get(RESUMEN, params={"mes": malo}, headers=h)).status_code == 422


async def test_diciembre_termina_en_enero():
    from core.ayuda.bandeja import resumen

    anio = 1000 + uuid.uuid4().int % 900
    tid, _ = await _negocio()
    await _sembrar(tid, datetime(anio, 12, 31, 23, 59, tzinfo=UTC))
    await _sembrar(tid, datetime(anio + 1, 1, 1, tzinfo=UTC))
    assert (await resumen(datetime(anio, 12, 5, tzinfo=UTC).date())).preguntas == 1
