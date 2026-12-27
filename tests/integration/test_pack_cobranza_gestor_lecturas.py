"""App del gestor: lecturas de estadísticas, tarjeta, notas, liquidaciones y notificaciones (HU-COB-06).

Rutas que la APK usa y que la matriz de auditoría (`auditoria.md` de SPEC-57) daba por cubiertas por
`test_pack_cobranza_permisos_gestor.py`, pero que la corrida de la suite completa del 2026-12-19 no encontró en
ninguna prueba. Requiere el stack local.
"""

from __future__ import annotations

import gc
import os
import uuid

import pytest
from test_pack_cobranza_permisos_gestor import TODOS, _escenario, _fijar_permisos, _pago

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


async def _gestor(app_client, clave: str):
    esc = await _escenario(app_client, clave)
    await _fijar_permisos(esc, set(TODOS))
    return esc


async def test_tarjeta_refleja_saldo_pendiente_y_baja_con_el_pago(app_client) -> None:
    esc = await _gestor(app_client, "lect-tarjeta")
    url = f"{esc.ruta}/clientes/{esc.cliente_id}/tarjeta"

    r = await app_client.get(url, headers=esc.h())
    assert r.status_code == 200, r.text
    tarjeta = r.json()
    assert tarjeta["clienteId"] == str(esc.cliente_id) and tarjeta["carteraId"] == str(esc.cartera_id)
    assert tarjeta["nombre"] == "Cliente P"
    assert tarjeta["saldoPendiente"] == 130000 and tarjeta["diasMora"] == 0  # 13 cuotas de 10.000 por vencer

    pago = await app_client.post(f"{esc.ruta}/visitas/pago", json=_pago(esc), headers=esc.h())
    assert pago.status_code == 201, pago.text
    r = await app_client.get(url, headers=esc.h())
    assert r.status_code == 200, r.text
    assert r.json()["saldoPendiente"] == 120000

    r = await app_client.get(f"{esc.ruta}/clientes/{uuid.uuid4()}/tarjeta", headers=esc.h())
    assert r.status_code == 404, r.text


async def test_tarjeta_trae_las_fotos_y_no_deja_conexiones_abiertas(app_client) -> None:
    """Las fotos se leen con la sesión del negocio abierta. Leerlas después de cerrarla las devolvía siempre vacías (la
    RLS no ve filas sin negocio) y dejaba una transacción abierta que bloqueaba los `CREATE INDEX CONCURRENTLY`."""
    from pack_cobranza.models import ClienteEvidencia

    from core.db.session import get_engine, get_session
    from core.shared.tenant import tenant_scope

    esc = await _gestor(app_client, "lect-fotos")
    fotos = {tipo: uuid.uuid4() for tipo in ("foto_facial", "documento_frente", "documento_reverso")}
    async with tenant_scope(esc.tid):
        async with get_session() as session:
            session.add_all(
                ClienteEvidencia(id=evid, tenant_id=esc.tid, cliente_id=esc.cliente_id, tipo=tipo, ruta_archivo="x.jpg")
                for tipo, evid in fotos.items()
            )

    gc.collect()  # una fuga de otra prueba no debe contar aquí
    en_uso = get_engine().pool.checkedout()
    r = await app_client.get(f"{esc.ruta}/clientes/{esc.cliente_id}/tarjeta", headers=esc.h())
    assert get_engine().pool.checkedout() == en_uso
    assert r.status_code == 200, r.text
    tarjeta = r.json()
    base = f"/clientes/{esc.cliente_id}/evidencia"
    assert tarjeta["fotoUrl"] == f"{base}/{fotos['foto_facial']}"
    assert tarjeta["documentoFrenteUrl"] == f"{base}/{fotos['documento_frente']}"
    assert tarjeta["documentoReversoUrl"] == f"{base}/{fotos['documento_reverso']}"


async def test_notas_y_liquidaciones_se_leen_de_la_cartera(app_client) -> None:
    esc = await _gestor(app_client, "lect-notas")

    r = await app_client.post(f"{esc.ruta}/notas", json={"nota": "Pasar el viernes por la tarde"}, headers=esc.h())
    assert r.status_code == 201, r.text
    r = await app_client.get(f"{esc.ruta}/notas", headers=esc.h())
    assert r.status_code == 200, r.text
    nota = next(n for n in r.json() if n["nota"] == "Pasar el viernes por la tarde")
    assert nota["carteraId"] == str(esc.cartera_id) and nota["creadoPorRol"]

    antes = await app_client.get(f"{esc.ruta}/liquidaciones", headers=esc.h())
    assert antes.status_code == 200, antes.text
    r = await app_client.post(f"{esc.ruta}/liquidaciones", json={}, headers=esc.h())
    assert r.status_code in (200, 201), r.text
    despues = await app_client.get(f"{esc.ruta}/liquidaciones", headers=esc.h())
    assert despues.status_code == 200, despues.text
    assert len(despues.json()) == len(antes.json()) + 1


async def test_estadisticas_cuentan_los_clientes_de_la_cartera(app_client) -> None:
    esc = await _gestor(app_client, "lect-estad")
    r = await app_client.get(f"{esc.ruta}/estadisticas", headers=esc.h())
    assert r.status_code == 200, r.text
    datos = r.json()
    assert datos["carteraId"] == str(esc.cartera_id)
    assert datos["actual"]["totalClientes"] == 1
    assert datos["actual"]["clientesAtrasados"] == 0
    assert datos["anterior"] is None and datos["deltas"] == {}  # sin snapshot previo


async def test_notificaciones_muestran_lo_registrado_solo_al_negocio_dueno(app_client) -> None:
    a = await _gestor(app_client, "lect-notif-a")
    b = await _gestor(app_client, "lect-notif-b")
    pago = await app_client.post(f"{a.ruta}/visitas/pago", json=_pago(a), headers=a.h())
    assert pago.status_code == 201, pago.text

    r = await app_client.get("/api/pack/pack_cobranza/gestor/notificaciones", headers=a.h())
    assert r.status_code == 200, r.text
    pagos = [n for n in r.json() if n["tipo"] == "pago" and n["clienteId"] == str(a.cliente_id)]
    assert pagos, r.json()
    assert pagos[0]["carteraId"] == str(a.cartera_id) and pagos[0]["carteraNombre"] == "Cartera P"
    assert pagos[0]["monto"] == 10000

    r = await app_client.get("/api/pack/pack_cobranza/gestor/notificaciones", headers=b.h())
    assert r.status_code == 200, r.text
    assert all(n.get("clienteId") != str(a.cliente_id) for n in r.json())
    assert all(n["carteraId"] == str(b.cartera_id) for n in r.json())


async def test_lecturas_exigen_token_y_no_cruzan_negocios(app_client) -> None:
    a = await _gestor(app_client, "lect-aisl-a")
    b = await _gestor(app_client, "lect-aisl-b")
    lecturas = ("estadisticas", f"clientes/{a.cliente_id}/tarjeta", "notas", "liquidaciones")

    r = await app_client.get("/api/pack/pack_cobranza/gestor/notificaciones")
    assert r.status_code == 401, r.text
    for ruta in lecturas:
        sin_token = await app_client.get(f"{a.ruta}/{ruta}")
        assert sin_token.status_code == 401, (ruta, sin_token.text)
        ajena = await app_client.get(f"{a.ruta}/{ruta}", headers=b.h())
        assert ajena.status_code == 404, (ruta, ajena.text)
        invalida = await app_client.get(f"/api/pack/pack_cobranza/gestor/carteras/no-es-uuid/{ruta}", headers=a.h())
        assert invalida.status_code == 400, (ruta, invalida.text)
