"""API de tipos de pago del negocio y de la selección del agente (ADR-0220, HU-PAG-02).

- CRUD en `/api/v1/pack/payments/types`: leer con `settings`, escribir con `settings` de escritura.
- El catálogo informa cada `kind`, el uso y el tope del plan; el tope responde 409 `plan_limit_tipos_de_pago`.
- Las reglas de negocio (no quedar sin un tipo activo, contra entrega no se borra) responden 409 con su mensaje.
- Selección del agente en `/api/v1/pack/commerce/agents/{id}/payment-types`.
- Un negocio no ve ni toca los tipos de otro.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from _api_helpers import ADMIN_EMAIL, api_headers, uniq

pytestmark = [
    pytest.mark.aislamiento,  # topes y aislamiento por negocio (ADR-0220)
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

TIPOS = "/api/v1/pack/payments/types"
BANCO = {"entity": "Bancolombia", "accountNumber": "123-456-78"}


async def _negocio(plan: str = "empresarial") -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("api-tp")
    tid, _ = await onboard_tenant(
        name=f"API tipos {slug}", slug=slug, admin_email=ADMIN_EMAIL, plan=plan, sembrar_ejemplos=False
    )
    return tid


def _transferencia(nombre: str = "Bancolombia", numero: str = "123-456-78") -> dict[str, Any]:
    return {"kind": "transferencia", "nombre": nombre, "config": {**BANCO, "accountNumber": numero}}


async def _gestor_con_settings(tid: uuid.UUID, app_client, rol: str) -> dict[str, str]:
    """Un colaborador (o propietario) del negocio con `settings` de escritura, que NO es admin de plataforma."""
    from _api_helpers import api_headers as _headers

    from core.admin.auth import hash_password
    from core.db.models import Admin, AdminPermission, TenantUser
    from core.db.session import get_session

    email = f"{rol}-{uuid.uuid4().hex[:8]}@example.test"
    async with get_session() as session:
        admin = Admin(email=email, password_hash=hash_password("clave-segura-123"), role="colaborador")
        session.add(admin)
        await session.flush()
        session.add(TenantUser(tenant_id=tid, admin_id=admin.id, role=rol))
        session.add(AdminPermission(admin_id=admin.id, tenant_id=tid, section="settings", access="write"))
    return await _headers(app_client, tid, email=email, password="clave-segura-123")


async def test_mover_dinero_exige_ser_propietario_o_master_pero_apagar_no(app_client) -> None:
    tid = await _negocio()
    master = await api_headers(app_client, tid)
    gestor = await _gestor_con_settings(tid, app_client, "colaborador")
    tipo = (await app_client.post(TIPOS, headers=master, json=_transferencia())).json()
    ruta = f"{TIPOS}/{tipo['id']}"

    # Con `settings` de escritura el colaborador ve y enciende/apaga, pero no toca cuentas de cobro.
    assert (await app_client.get(TIPOS, headers=gestor)).status_code == 200
    assert (await app_client.post(TIPOS, headers=gestor, json=_transferencia("Otra", "999"))).status_code == 403
    assert (await app_client.patch(ruta, headers=gestor, json={"config": {**BANCO, "accountNumber": "1"}})).status_code == 403
    assert (await app_client.patch(ruta, headers=gestor, json={"instructions": "Paga a otra cuenta"})).status_code == 403
    assert (await app_client.post(f"{ruta}/default", headers=gestor)).status_code == 403
    assert (await app_client.delete(ruta, headers=gestor)).status_code == 403
    apagado = await app_client.patch(ruta, headers=gestor, json={"enabled": False})
    assert apagado.status_code == 200 and apagado.json()["enabled"] is False
    assert (await app_client.patch(ruta, headers=gestor, json={"enabled": True})).status_code == 200

    # Contra entrega no maneja ninguna cuenta: el colaborador sigue pudiendo editarla.
    contra = next(t for t in (await app_client.get(TIPOS, headers=gestor)).json()["items"] if t["kind"] == "contra_entrega")
    editado = await app_client.patch(f"{TIPOS}/{contra['id']}", headers=gestor, json={"instructions": "Paga al recibir"})
    assert editado.status_code == 200, editado.text

    # Lo que el colaborador no pudo hacer, no ocurrió.
    nombres = [t["nombre"] for t in (await app_client.get(TIPOS, headers=master)).json()["items"]]
    assert nombres.count("Bancolombia") == 1 and "Otra" not in nombres


async def test_el_propietario_con_settings_si_puede_mover_dinero(app_client) -> None:
    tid = await _negocio()
    dueno = await _gestor_con_settings(tid, app_client, "owner")
    r = await app_client.post(TIPOS, headers=dueno, json=_transferencia())
    assert r.status_code == 201, r.text
    assert (await app_client.patch(f"{TIPOS}/{r.json()['id']}", headers=dueno, json={"nombre": "Ahorros"})).status_code == 200
    assert (await app_client.delete(f"{TIPOS}/{r.json()['id']}", headers=dueno)).status_code == 204


async def test_listar_trae_contra_entrega_y_el_catalogo_con_uso_y_tope(app_client) -> None:
    tid = await _negocio("free")
    h = await api_headers(app_client, tid)
    r = await app_client.get(TIPOS, headers=h)
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert [(t["kind"], t["enabled"]) for t in cuerpo["items"]] == [("contra_entrega", True)]
    assert cuerpo["uso"] == {"usados": 0, "limite": 2}  # contra entrega no cuenta
    assert {k["kind"] for k in cuerpo["kinds"]} == {"contra_entrega", "transferencia", "pago_en_linea"}


async def test_crear_editar_apagar_y_borrar_una_transferencia(app_client) -> None:
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    r = await app_client.post(TIPOS, headers=h, json={**_transferencia(), "instructions": "Envía el comprobante"})
    assert r.status_code == 201, r.text
    tipo = r.json()
    assert (tipo["kind"], tipo["nombre"], tipo["enabled"], tipo["instructions"]) == (
        "transferencia", "Bancolombia", True, "Envía el comprobante",
    )

    r = await app_client.patch(f"{TIPOS}/{tipo['id']}", headers=h, json={"nombre": "Bancolombia ahorros", "enabled": False})
    assert r.status_code == 200, r.text
    assert (r.json()["nombre"], r.json()["enabled"]) == ("Bancolombia ahorros", False)

    assert (await app_client.delete(f"{TIPOS}/{tipo['id']}", headers=h)).status_code == 204
    nombres = [t["nombre"] for t in (await app_client.get(TIPOS, headers=h)).json()["items"]]
    assert nombres == ["Contra entrega"]


async def test_config_invalida_es_422_con_el_motivo(app_client) -> None:
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    r = await app_client.post(TIPOS, headers=h, json={"kind": "transferencia", "nombre": "Sin número", "config": {"entity": "Nequi"}})
    assert r.status_code == 422, r.text
    assert "entidad y el número" in r.text
    r = await app_client.post(TIPOS, headers=h, json={"kind": "cheque", "nombre": "Raro", "config": {}})
    assert r.status_code == 422


async def test_el_tope_del_plan_responde_409_con_su_codigo(app_client) -> None:
    tid = await _negocio("free")
    h = await api_headers(app_client, tid)
    for n in ("1", "2"):
        assert (await app_client.post(TIPOS, headers=h, json=_transferencia(f"T{n}", n))).status_code == 201
    r = await app_client.post(TIPOS, headers=h, json=_transferencia("T3", "3"))
    assert r.status_code == 409, r.text
    error = r.json()["error"]
    assert error["code"] == "plan_limit_tipos_de_pago"
    assert error["details"] == {"metric": "tipos_de_pago", "used": 2, "limit": 2}
    assert (await app_client.get(TIPOS, headers=h)).json()["uso"] == {"usados": 2, "limite": 2}


async def test_las_reglas_del_negocio_responden_409(app_client) -> None:
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    contra = (await app_client.get(TIPOS, headers=h)).json()["items"][0]
    r = await app_client.delete(f"{TIPOS}/{contra['id']}", headers=h)
    assert r.status_code == 409 and "no se borra" in r.text
    r = await app_client.patch(f"{TIPOS}/{contra['id']}", headers=h, json={"enabled": False})
    assert r.status_code == 409 and "al menos un tipo de pago activo" in r.text


async def test_tipo_inexistente_o_de_otro_negocio_es_404(app_client) -> None:
    a, b = await _negocio(), await _negocio()
    ha, hb = await api_headers(app_client, a), await api_headers(app_client, b)
    ajeno = (await app_client.post(TIPOS, headers=ha, json=_transferencia())).json()["id"]
    assert [t["nombre"] for t in (await app_client.get(TIPOS, headers=hb)).json()["items"]] == ["Contra entrega"]
    assert (await app_client.patch(f"{TIPOS}/{ajeno}", headers=hb, json={"nombre": "X"})).status_code == 404
    assert (await app_client.delete(f"{TIPOS}/{ajeno}", headers=hb)).status_code == 404
    assert (await app_client.patch(f"{TIPOS}/{uuid.uuid4()}", headers=ha, json={"nombre": "X"})).status_code == 404


async def test_sin_sesion_no_hay_acceso(app_client) -> None:
    assert (await app_client.get(TIPOS)).status_code in (401, 403)


async def _agente(tid: uuid.UUID) -> uuid.UUID:
    from sqlalchemy import text

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            r = await session.execute(
                text(
                    "insert into agents (tenant_id, key, kind, name) values (:t, :k, 'specialist', 'Ventas') returning id"
                ),
                {"t": tid, "k": "ventas"},
            )
            return r.scalar_one()


async def test_seleccion_del_agente_guardar_leer_y_volver_al_valor_por_defecto(app_client) -> None:
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    agente = await _agente(tid)
    ruta = f"/api/v1/pack/commerce/agents/{agente}/payment-types"
    banco = (await app_client.post(TIPOS, headers=h, json=_transferencia())).json()["id"]
    contra = (await app_client.get(TIPOS, headers=h)).json()["items"][0]["id"]

    r = await app_client.get(ruta, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["personalizada"] is False
    assert {t["id"] for t in r.json()["items"]} == {contra, banco}  # por defecto: todo lo activo

    r = await app_client.put(ruta, headers=h, json={"type_ids": [banco]})
    assert r.status_code == 200, r.text
    assert (r.json()["personalizada"], [t["id"] for t in r.json()["items"]]) == (True, [banco])

    r = await app_client.put(ruta, headers=h, json={"type_ids": []})
    assert r.status_code == 422, r.text  # vacío no es «sin tipos»: se vuelve al valor por defecto con DELETE

    assert (await app_client.delete(ruta, headers=h)).status_code == 204
    assert (await app_client.get(ruta, headers=h)).json()["personalizada"] is False


async def test_seleccion_con_un_id_ajeno_o_un_agente_ajeno(app_client) -> None:
    a, b = await _negocio(), await _negocio()
    ha = await api_headers(app_client, a)
    agente_a = await _agente(a)
    ajeno = (await app_client.post(TIPOS, headers=await api_headers(app_client, b), json=_transferencia())).json()["id"]
    ruta = f"/api/v1/pack/commerce/agents/{agente_a}/payment-types"
    r = await app_client.put(ruta, headers=ha, json={"type_ids": [ajeno]})
    assert r.status_code == 422, r.text
    r = await app_client.get(f"/api/v1/pack/commerce/agents/{uuid.uuid4()}/payment-types", headers=ha)
    assert r.status_code == 404
