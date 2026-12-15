"""ADR-0221 · HU-FAC-05 (bandeja) · `/api/v1/pack/invoicing/invoices` contra la BD real (rol `app_runtime`, RLS) y el API.

- Lista con etiquetas en español, conteos por estado y filtros; nunca un estado crudo.
- Permisos: la bandeja es opt-in (ADR-0169): un colaborador sin concesión no entra; con lectura ve, con escritura actúa.
- Una factura de otro negocio responde 404 en toda acción, y las acciones respetan la tabla de estados (doble clic: no-op).
- Descarga con enlace firmado y auditoría; exportación sin inyección de fórmulas.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import select, text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

CLAVE = "Clave-de-prueba-123"
BASE = "/api/v1/pack/invoicing/invoices"
FISCALES: dict[str, Any] = {
    "tax_id_type": "nit",
    "tax_id": "900123456-7",
    "legal_name": "Tienda Aurora SAS",
    "tax_regime": "responsable_de_iva",
    "address": "Calle 10 # 5-20, Bogotá",
    "billing_email": "facturas@aurora.example.test",
}
PERFIL = {"name": "Ana Pérez", "email": "ana@correo.example.test", "tipo_documento": "cc", "id_document": "1020304050"}


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


async def _negocio(**config: Any) -> uuid.UUID:
    from _habilidades import onboard_tenant
    from pack_invoicing import emisor

    from core.shared.tenant import tenant_scope

    slug = uniq("fac05")
    tid, _ = await onboard_tenant(name=f"F {slug}", slug=slug, packs=[], sembrar_ejemplos=False, plan="premium")
    async with tenant_scope(tid):
        await emisor.guardar({**FISCALES, "enabled": True, "mode": "aprobar", **config})
    return tid


async def _admin(tid: uuid.UUID, rol: str, *, secciones: dict[str, str] | None = None) -> str:
    from core.admin.auth import hash_password
    from core.db.models import Admin, AdminPermission, TenantUser
    from core.db.session import get_session

    email = f"{uniq('fac05')}@example.test"
    async with get_session() as session:
        admin = Admin(email=email, password_hash=hash_password(CLAVE), role="colaborador")
        session.add(admin)
        await session.flush()
        session.add(TenantUser(tenant_id=tid, admin_id=admin.id, role=rol))
        for seccion, acceso in (secciones or {}).items():
            session.add(AdminPermission(admin_id=admin.id, section=seccion, access=acceso, tenant_id=tid))
    return email


async def _cabeceras(app_client: Any, tid: uuid.UUID, rol: str, **kw: Any) -> dict[str, str]:
    return await api_headers(app_client, tid, email=await _admin(tid, rol, **kw), password=CLAVE)


async def _cliente(tid: uuid.UUID, atributos: dict[str, Any] | None = None) -> tuple[uuid.UUID, uuid.UUID]:
    from core.db.models import Conversation, Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        c = Customer(tenant_id=tid, channel="test", external_id=f"test:{uuid.uuid4().hex[:10]}", attributes=atributos or {})
        session.add(c)
        await session.flush()
        conv = Conversation(tenant_id=tid, customer_id=c.id, channel="test", status="open")
        session.add(conv)
        await session.flush()
        return c.id, conv.id


async def _pedido(tid: uuid.UUID, *, numero: str = "OC-0001", metodo: str = "transferencia", perfil: bool = True) -> Any:
    from pack_invoicing.handler import al_pedido_pagado
    from pack_invoicing.models import Factura

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    cliente, conv = await _cliente(tid, PERFIL if perfil else {})
    order_id = uuid.uuid4()
    async with tenant_scope(tid):
        await al_pedido_pagado(
            snapshot="order/1",
            order_id=str(order_id),
            customer_id=str(cliente),
            conversation_id=str(conv),
            channel="whatsapp",
            payment_method=metodo,
            public_order_number=numero,
            currency="COP",
            subtotal="1000.00",
            discount="0.00",
            total="1000.00",
            lines=[{"variant_id": str(uuid.uuid4()), "description": "Camiseta", "quantity": 1, "unit_price": "1000.00", "line_total": "1000.00"}],
        )
    async with tenant_scope(tid), get_session() as session:
        return (await session.execute(select(Factura).where(Factura.order_id == order_id))).scalar_one()


async def _emitida(tid: uuid.UUID, *, numero: str = "OC-0002") -> Any:
    from pack_invoicing import emision

    fila = await _pedido(tid, numero=numero, metodo="pago_en_linea")
    await _sql(tid, "update pack_invoicing_invoices set status = 'emitiendo', next_attempt_at = now() where id = :i", i=fila.id)
    await emision.procesar_negocio(tid)
    despues = await _fila(tid, fila.id)
    assert despues.status == "emitida" and despues.pdf_key
    return despues


async def _sql(tid: uuid.UUID, sentencia: str, **params: Any) -> list[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        resultado = await session.execute(text(sentencia), params)
        return list(resultado.all()) if getattr(resultado, "returns_rows", False) else []


async def _fila(tid: uuid.UUID, invoice_id: uuid.UUID) -> Any:
    from pack_invoicing.models import Factura

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        return (await session.execute(select(Factura).where(Factura.id == invoice_id))).scalar_one()


# ───────────────────────────── lectura ─────────────────────────────


async def test_la_lista_trae_etiquetas_en_espanol_conteos_y_filtros(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await _cabeceras(app_client, tid, "owner")
    pendiente = await _pedido(tid, numero="OC-0001")
    esperando = await _pedido(tid, numero="OC-0003", perfil=False)
    await _emitida(tid, numero="OC-0002")
    r = await app_client.get(BASE, headers=h)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    cuerpo = r.json()
    assert cuerpo["total"] == 3 and cuerpo["counts"]["pendiente_aprobacion"] == 1 and cuerpo["counts"]["esperando_datos"] == 1
    for item in cuerpo["items"]:
        assert item["status_label"] != item["status"] and "_" not in item["status_label"]
        assert item["document_label"] in {"Comprobante interno", "Factura electrónica", "Documento de prueba"}
    por_estado = {i["status"]: i for i in cuerpo["items"]}
    assert por_estado["pendiente_aprobacion"]["actions"] == ["approve", "discard"]
    assert "complete_data" in por_estado["esperando_datos"]["actions"]
    assert "download" in por_estado["emitida"]["actions"]
    assert por_estado["emitida"]["delivery"]["label"]

    assert (await app_client.get(BASE, headers=h, params={"status": "emitida"})).json()["total"] == 1
    assert (await app_client.get(BASE, headers=h, params={"q": "OC-0003"})).json()["items"][0]["id"] == str(esperando.id)
    assert (await app_client.get(BASE, headers=h, params={"q": "%"})).json()["total"] == 0  # el comodín no es un comodín
    assert (await app_client.get(BASE, headers=h, params={"customer": "ana"})).json()["total"] == 2
    assert (await app_client.get(BASE, headers=h, params={"date_from": "2999-01-01"})).json()["total"] == 0
    assert (await app_client.get(BASE, headers=h, params={"status": "inventado"})).status_code == 422
    assert pendiente.id


async def test_el_detalle_explica_que_falta_y_no_muestra_el_nombre_interno(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await _cabeceras(app_client, tid, "owner")
    fila = await _pedido(tid, perfil=False)
    detalle = (await app_client.get(f"{BASE}/{fila.id}", headers=h)).json()
    assert detalle["status"] == "esperando_datos" and detalle["missing"] and detalle["data_deadline"]
    assert detalle["lines"][0]["description"] == "Camiseta"


# ───────────────────────────── permisos y aislamiento ─────────────────────────────


async def test_un_colaborador_sin_concesion_no_entra_y_con_lectura_solo_ve(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    fila = await _pedido(tid)
    sin = await _cabeceras(app_client, tid, "colaborador")
    assert (await app_client.get(BASE, headers=sin)).status_code == 403  # opt-in: no hereda la sección
    assert (await app_client.get(f"{BASE}/{fila.id}", headers=sin)).status_code == 403
    lectura = await _cabeceras(app_client, tid, "colaborador", secciones={"pack_invoicing": "read"})
    assert (await app_client.get(BASE, headers=lectura)).status_code == 200
    assert (await app_client.post(f"{BASE}/{fila.id}/approve", headers=lectura)).status_code == 403
    escritura = await _cabeceras(app_client, tid, "colaborador", secciones={"pack_invoicing": "write"})
    assert (await app_client.post(f"{BASE}/{fila.id}/approve", headers=escritura)).status_code == 200
    # La configuración sigue siendo solo del propietario aunque tenga la bandeja.
    assert (await app_client.get("/api/v1/pack/invoicing/settings", headers=escritura)).status_code == 403


async def test_una_factura_de_otro_negocio_responde_404_en_toda_accion(app_client) -> None:  # type: ignore[no-untyped-def]
    a, b = await _negocio(), await _negocio()
    ajena = await _pedido(a)
    h = await _cabeceras(app_client, b, "owner")
    assert (await app_client.get(BASE, headers=h)).json()["total"] == 0
    for metodo, ruta, cuerpo in (
        ("get", "", None),
        ("get", "/download", None),
        ("post", "/approve", None),
        ("post", "/discard", {"reason": "no va"}),
        ("post", "/retry", None),
        ("post", "/verify", None),
        ("post", "/data", {"name": "X"}),
        ("post", "/final-consumer", None),
        ("post", "/resend", None),
    ):
        r = await getattr(app_client, metodo)(f"{BASE}/{ajena.id}{ruta}", headers=h, **({"json": cuerpo} if cuerpo else {}))
        assert r.status_code == 404, (metodo, ruta, r.status_code)
    assert (await _fila(a, ajena.id)).status == "pendiente_aprobacion"  # nada se movió


# ───────────────────────────── acciones ─────────────────────────────


async def test_aprobar_dos_veces_no_hace_nada_la_segunda(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await _cabeceras(app_client, tid, "owner")
    fila = await _pedido(tid)
    primera = await app_client.post(f"{BASE}/{fila.id}/approve", headers=h)
    assert primera.status_code == 200 and primera.json()["status"] == "emitiendo"
    segunda = await app_client.post(f"{BASE}/{fila.id}/approve", headers=h)
    assert segunda.status_code == 409
    assert (await _fila(tid, fila.id)).status == "emitiendo"


async def test_descartar_exige_motivo_y_rechaza_campos_de_mas(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await _cabeceras(app_client, tid, "owner")
    fila = await _pedido(tid)
    assert (await app_client.post(f"{BASE}/{fila.id}/discard", headers=h, json={})).status_code == 422
    assert (await app_client.post(f"{BASE}/{fila.id}/discard", headers=h, json={"reason": "ok", "status": "emitida"})).status_code == 422
    hecho = await app_client.post(f"{BASE}/{fila.id}/discard", headers=h, json={"reason": "Pedido duplicado"})
    assert hecho.status_code == 200 and hecho.json()["status"] == "descartada"
    despues = await _fila(tid, fila.id)
    assert despues.discarded_reason == "Pedido duplicado" and despues.discarded_by is not None


async def test_requiere_revision_solo_se_descarta_tras_verificar_y_monto_no_cuadra_solo_descarta(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await _cabeceras(app_client, tid, "owner")
    agotada = await _pedido(tid, numero="OC-0010")
    await _sql(tid, "update pack_invoicing_invoices set status = 'requiere_revision', pending_reason = 'reintentos_agotados' where id = :i", i=agotada.id)
    visto = (await app_client.get(f"{BASE}/{agotada.id}", headers=h)).json()
    assert visto["actions"] == ["verify", "retry"]  # Consultar y Reintentar; descartar solo tras consultar
    assert visto["reason_label"]
    assert (await app_client.post(f"{BASE}/{agotada.id}/discard", headers=h, json={"reason": "sin consulta"})).status_code == 409
    assert (await app_client.post(f"{BASE}/{agotada.id}/verify", headers=h)).status_code == 200
    despues = (await app_client.get(f"{BASE}/{agotada.id}", headers=h)).json()
    assert {"retry", "discard"} <= set(despues["actions"]) and despues["verified"] is True

    torcida = await _pedido(tid, numero="OC-0011")
    await _sql(tid, "update pack_invoicing_invoices set status = 'requiere_revision', pending_reason = 'monto_no_cuadra' where id = :i", i=torcida.id)
    assert (await app_client.get(f"{BASE}/{torcida.id}", headers=h)).json()["actions"] == ["discard"]
    assert (await app_client.post(f"{BASE}/{torcida.id}/retry", headers=h)).status_code == 409


async def test_reintentar_una_rechazada_la_manda_a_emitir_con_llave_nueva(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    colaborador = await _cabeceras(app_client, tid, "colaborador", secciones={"pack_invoicing": "write"})
    fila = await _pedido(tid)
    await _sql(tid, "update pack_invoicing_invoices set status = 'rechazada', rejection_code = 'datos' where id = :i", i=fila.id)
    r = await app_client.post(f"{BASE}/{fila.id}/retry", headers=colaborador)  # no solo el propietario
    assert r.status_code == 200 and r.json()["status"] == "emitiendo"
    assert (await _fila(tid, fila.id)).intento == fila.intento + 1


async def test_completar_datos_reevalua_y_un_dato_invalido_no_guarda(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await _cabeceras(app_client, tid, "owner")
    fila = await _pedido(tid, perfil=False)
    malo = await app_client.post(f"{BASE}/{fila.id}/data", headers=h, json={"name": "Ana", "email": "no-es-correo"})
    assert malo.status_code == 422
    assert (await _fila(tid, fila.id)).customer_data.get("name") in (None, "")
    assert (await app_client.post(f"{BASE}/{fila.id}/data", headers=h, json={})).status_code == 422
    parcial = await app_client.post(f"{BASE}/{fila.id}/data", headers=h, json={"name": "Ana Pérez"})
    assert parcial.json()["status"] == "esperando_datos"
    completo = await app_client.post(f"{BASE}/{fila.id}/data", headers=h, json={"email": "ana@correo.example.test"})
    assert completo.json()["status"] == "pendiente_aprobacion"


async def test_consumidor_final_solo_si_el_negocio_lo_permite(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await _cabeceras(app_client, tid, "owner")
    fila = await _pedido(tid, perfil=False)
    assert "final_consumer" not in (await app_client.get(f"{BASE}/{fila.id}", headers=h)).json()["actions"]
    assert (await app_client.post(f"{BASE}/{fila.id}/final-consumer", headers=h)).status_code == 409
    permite = await _negocio(allow_final_consumer=True)
    h2 = await _cabeceras(app_client, permite, "owner")
    otra = await _pedido(permite, perfil=False)
    assert "final_consumer" in (await app_client.get(f"{BASE}/{otra.id}", headers=h2)).json()["actions"]
    assert (await app_client.post(f"{BASE}/{otra.id}/final-consumer", headers=h2)).json()["status"] == "pendiente_aprobacion"


async def test_reenviar_solo_si_la_entrega_fallo_y_vuelve_a_la_cola(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await _cabeceras(app_client, tid, "owner")
    fila = await _emitida(tid)
    assert (await app_client.post(f"{BASE}/{fila.id}/resend", headers=h)).status_code == 409  # aún no falló
    await _sql(tid, "update pack_invoicing_invoices set delivery_state = 'fallida', delivery_error = 'envio_fallo' where id = :i", i=fila.id)
    visto = (await app_client.get(f"{BASE}/{fila.id}", headers=h)).json()
    assert "resend" in visto["actions"] and visto["delivery"]["error_label"].startswith("Falló el envío")
    assert (await app_client.post(f"{BASE}/{fila.id}/resend", headers=h)).status_code == 200
    despues = await _fila(tid, fila.id)
    assert despues.delivery_state == "reintentar" and despues.delivery_error is None


async def test_descarga_con_enlace_firmado_y_auditoria(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await _cabeceras(app_client, tid, "owner")
    emitida = await _emitida(tid)
    lectura = await _cabeceras(app_client, tid, "colaborador", secciones={"pack_invoicing": "read"})
    assert (await app_client.get(f"{BASE}/{emitida.id}/download", headers=lectura)).status_code == 403  # solo con escritura
    assert (await app_client.get(f"{BASE}/export", headers=lectura)).status_code == 403
    pdf = await app_client.get(f"{BASE}/{emitida.id}/download", headers=h)
    assert pdf.status_code == 200 and "/api/v1/files/" in pdf.json()["url"] and pdf.json()["expires_in"] == 86400
    assert pdf.headers["cache-control"] == "no-store"
    assert (await app_client.get(f"{BASE}/{emitida.id}/download", headers=h, params={"kind": "xml"})).status_code == 404  # un comprobante no tiene XML
    pendiente = await _pedido(tid)
    assert (await app_client.get(f"{BASE}/{pendiente.id}/download", headers=h)).status_code == 404  # sin documento todavía
    auditoria = await _sql(tid, "select count(*) from audit_log where action = 'invoicing_invoice_downloaded'")
    assert auditoria[0][0] >= 1


async def test_exportar_audita_y_no_deja_pasar_formulas(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await _cabeceras(app_client, tid, "owner")
    fila = await _pedido(tid, perfil=False)
    await _sql(tid, "update pack_invoicing_invoices set customer_data = jsonb_build_object('name', '=HYPERLINK(\"http://x\")') where id = :i", i=fila.id)
    r = await app_client.get(f"{BASE}/export", headers=h)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert r.headers["x-export-truncated"] == "0"
    assert "'=HYPERLINK" in r.text and ",=HYPERLINK" not in r.text
    sin = await _cabeceras(app_client, tid, "colaborador")
    assert (await app_client.get(f"{BASE}/export", headers=sin)).status_code == 403
    auditoria = await _sql(tid, "select count(*) from audit_log where action = 'invoicing_invoices_exported'")
    assert auditoria[0][0] == 1


async def test_reenviar_no_se_ofrece_con_una_causa_permanente(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await _cabeceras(app_client, tid, "owner")
    fila = await _emitida(tid)
    await _sql(tid, "update pack_invoicing_invoices set delivery_state = 'fallida', delivery_error = 'caducada' where id = :i", i=fila.id)
    assert "resend" not in (await app_client.get(f"{BASE}/{fila.id}", headers=h)).json()["actions"]
