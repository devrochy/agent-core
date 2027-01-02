"""La API de campo exige `ver_cartera` en las lecturas de la cartera (agent-core#705, punto 1).

El permiso estaba en la matriz del gestor, pero ninguna lectura lo aplicaba: quitarlo no tenía efecto.
Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid

import pytest
from test_pack_cobranza_gestores_aislados import _otro
from test_pack_cobranza_permisos_gestor import (
    BASE,
    TODOS,
    Escenario,
    _escenario,
    _fijar_permisos,
    _pago,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

SIN_PERMISO = {"error": "sin permiso", "permiso": "ver_cartera"}
# Lecturas que no muestran datos de una cartera: sesión, equipo y la lista de carteras, que lleva los permisos a la app.
SIN_EXIGIR = {"/auth/invitaciones", "/gestor/dispositivo", "/gestor/mis-carteras", "/mis-carteras"}


async def _lecturas(app_client, esc: Escenario) -> dict[str, str]:
    """Plantilla de cada ruta GET protegida → URL real del escenario."""
    from pack_cobranza.models import ClienteEvidencia

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    evid = uuid.uuid4()
    async with tenant_scope(esc.tid):
        async with get_session() as session:
            session.add(ClienteEvidencia(id=evid, tenant_id=esc.tid, cliente_id=esc.cliente_id, tipo="foto_facial", ruta_archivo="no-existe.jpg"))
    r = await app_client.post(f"{esc.ruta}/liquidaciones", json={}, headers=esc.h(esc.token_owner))
    assert r.status_code == 201, r.text
    ids = {
        "cartera_id": esc.cartera_id, "cliente_id": esc.cliente_id, "prestamo_id": esc.prestamo_id,
        "cuota_id": esc.cuota_ids[0], "liquidacion_id": r.json()["id"], "ev_id": evid,
    }  # fmt: skip
    cartera = "/gestor/carteras/{cartera_id}"
    plantillas = (
        "/gestor/notificaciones",
        f"{cartera}/trayecto-diario",
        f"{cartera}/estadisticas",
        f"{cartera}/clientes",
        f"{cartera}/clientes/{{cliente_id}}/tarjeta",
        f"{cartera}/clientes/{{cliente_id}}/prestamos",
        f"{cartera}/prestamos/{{prestamo_id}}/estado-cuenta",
        f"{cartera}/prestamos/{{prestamo_id}}/cuotas/{{cuota_id}}/detalle",
        f"{cartera}/notas",
        f"{cartera}/liquidaciones",
        f"{cartera}/liquidaciones/{{liquidacion_id}}/export-pdf",
        "/clientes/{cliente_id}/evidencia/{ev_id}",
        "/sync-offline/trayecto-diario",
        "/carteras/{cartera_id}/clientes-dia",
    )
    return {p: BASE + p.format(**ids) for p in plantillas}


async def test_sin_ver_cartera_ninguna_lectura_muestra_la_cartera(app_client) -> None:
    from pack_cobranza.api import router as v1
    from pack_cobranza.api_gestor import router as v2

    esc = await _escenario(app_client, "ver-cartera")
    lecturas = await _lecturas(app_client, esc)
    # Una ruta GET nueva tiene que entrar en esta prueba o en las que no lo exigen.
    rutas = {r.path.removeprefix(BASE) for router in (v1, v2) for r in router.routes if "GET" in r.methods}  # type: ignore[attr-defined]
    assert rutas == set(lecturas) | SIN_EXIGIR

    await _fijar_permisos(esc, set(TODOS) - {"ver_cartera"})
    for plantilla, url in lecturas.items():
        r = await app_client.get(url, headers=esc.h())
        assert r.status_code == 403 and r.json() == SIN_PERMISO, (plantilla, r.status_code, r.text)
    r = await app_client.post(f"{esc.ruta}/trayecto", headers=esc.h())  # calcula la ruta y devuelve sus clientes
    assert r.status_code == 403 and r.json() == SIN_PERMISO, r.text

    # La lista de carteras sigue: de ahí saca la app los permisos.
    r = await app_client.get(f"{BASE}/gestor/mis-carteras", headers=esc.h())
    assert r.status_code == 200, r.text
    assert {"permiso": "ver_cartera", "habilitado": False} in r.json()[0]["permisos"]


async def test_con_ver_cartera_o_como_propietario_las_lecturas_siguen(app_client) -> None:
    esc = await _escenario(app_client, "ver-cartera")
    lecturas = await _lecturas(app_client, esc)
    await _fijar_permisos(esc, {"ver_cartera"})
    for token in (esc.token_gestor, esc.token_owner):
        for plantilla, url in lecturas.items():
            r = await app_client.get(url, headers=esc.h(token))
            if "evidencia" in plantilla:  # pasa el permiso; el archivo de prueba no existe
                assert r.status_code == 404 and r.json()["error"] == "archivo no disponible", r.text
            else:
                assert r.status_code == 200, (plantilla, r.text)
        r = await app_client.post(f"{esc.ruta}/trayecto", headers=esc.h(token))
        assert r.status_code == 201, r.text


async def test_sin_ver_cartera_no_se_distingue_una_cartera_ajena_y_se_puede_cobrar(app_client) -> None:
    esc = await _escenario(app_client, "ver-cartera")
    o = await _otro(app_client, esc)
    await _fijar_permisos(esc, {"registrar_pago"})

    # Un id ajeno sigue siendo 404, no 403.
    r = await app_client.get(f"{o.ruta}/clientes", headers=esc.h())
    assert r.status_code == 404, r.text
    r = await app_client.get(f"{BASE}/clientes/{o.cliente_id}/evidencia/{o.evidencia_id}", headers=esc.h())
    assert r.status_code == 404 and r.json()["error"] == "evidencia no encontrada", r.text
    # Las escrituras dependen de su propio permiso.
    r = await app_client.post(f"{esc.ruta}/visitas/pago", json=_pago(esc), headers=esc.h())
    assert r.status_code == 201, r.text


async def test_sin_ver_cartera_generar_la_liquidacion_no_muestra_los_cobros(app_client) -> None:
    """Generar exige `generar_reporte`; los nombres y pagos del día son una lectura de la cartera."""
    esc = await _escenario(app_client, "ver-cartera-liq")
    await _fijar_permisos(esc, set(TODOS))
    r = await app_client.post(f"{esc.ruta}/visitas/pago", json=_pago(esc), headers=esc.h())
    assert r.status_code == 201, r.text
    r = await app_client.post(f"{esc.ruta}/liquidaciones", json={}, headers=esc.h())
    assert r.status_code == 201 and r.json()["pagos"], r.text
    await _fijar_permisos(esc, {"generar_reporte"})
    r = await app_client.post(f"{esc.ruta}/liquidaciones", json={}, headers=esc.h())
    assert r.status_code == 201, r.text
    assert r.json()["pagos"] == [] and r.json()["abonos"] == [] and r.json()["totalCobradoDia"] > 0
