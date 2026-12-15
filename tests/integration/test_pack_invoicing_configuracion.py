"""ADR-0221 · HU-FAC-01 · pack de facturación: configuración del emisor, credenciales selladas y consecutivos.

Contra la BD real (rol `app_runtime`, RLS forzada):
- Los datos fiscales se validan y se guardan por negocio; sin ellos no se enciende la facturación.
- Las credenciales del proveedor van selladas con AAD atado al negocio: nunca en claro en la base, nunca completas por
  la API, y un texto cifrado copiado a la fila de otro negocio no se descifra.
- Rotar sin ver: un campo ausente conserva lo guardado; reenviarlo lo reemplaza.
- `pack_invoicing_next_seq` es independiente por `(negocio, prefijo)` y el `WITH CHECK` rechaza un negocio ajeno.
- La tabla de facturas fuerza una factura por pedido, numeración única del comprobante y aprobación de transferencias.
- API: propietario y master leen; encender es solo de master; un colaborador (aunque tenga la sección) no entra.
- Dos negocios: cada uno ve y toca solo lo suyo.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from _api_helpers import api_headers, capturar_avisos, uniq
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

CLAVE = "Clave-de-prueba-123"
FISCALES: dict[str, Any] = {
    "tax_id_type": "nit",
    "tax_id": "900123456-7",
    "legal_name": "Tienda Aurora SAS",
    "tax_regime": "responsable_de_iva",
    "address": "Calle 10 # 5-20, Bogotá",
    "billing_email": "facturas@aurora.example.test",
}


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("fac01")
    tid, _ = await onboard_tenant(name=f"F {slug}", slug=slug, packs=[], sembrar_ejemplos=False, plan="premium")
    return tid


async def _sql(tid: uuid.UUID | None, sql: str, **params: Any) -> list[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            resultado = await session.execute(text(sql), params)
            return list(resultado.all()) if getattr(resultado, "returns_rows", False) else []


async def _guardar(tid: uuid.UUID, cambios: dict[str, Any], **kw: Any):  # type: ignore[no-untyped-def]
    from pack_invoicing import emisor

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await emisor.guardar(cambios, **kw)


async def _obtener(tid: uuid.UUID):  # type: ignore[no-untyped-def]
    from pack_invoicing import emisor

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await emisor.obtener()


# ------------------------------------------------------------------ valores por defecto
async def test_negocio_sin_configuracion_viene_apagado_en_modo_aprobar() -> None:
    tid = await _negocio()
    v = await _obtener(tid)
    assert v.id is None and v.enabled is False and v.mode == "aprobar"
    assert v.data_deadline_hours == 72 and v.prefix == "CI" and v.allow_final_consumer is False
    assert v.document_kind == "comprobante_interno"
    assert "tax_id" in v.missing and "billing_email" in v.missing


async def test_guardar_datos_fiscales_los_deja_por_negocio_y_apagados() -> None:
    tid = await _negocio()
    v, cambiados = await _guardar(tid, dict(FISCALES))
    assert v.id is not None and v.enabled is False and v.mode == "aprobar"
    assert set(FISCALES) <= set(cambiados)
    assert v.missing == () and v.tax_id == "900123456-7"
    assert (await _obtener(tid)).legal_name == "Tienda Aurora SAS"


# ------------------------------------------------------------------ validación
@pytest.mark.parametrize(
    ("cambios", "campo"),
    [
        ({"tax_id_type": "nit", "tax_id": "12-34"}, "tax_id"),
        ({"tax_id_type": "cc", "tax_id": "ab"}, "tax_id"),
        ({"tax_id_type": "pasaporte"}, "tax_id_type"),
        ({"billing_email": "no-es-un-correo"}, "billing_email"),
        ({"mode": "a_pedido"}, "mode"),
        ({"prefix": "SIM"}, "prefix"),
        ({"prefix": "ESTE-ES-LARGO"}, "prefix"),
        ({"data_deadline_hours": 0}, "data_deadline_hours"),
        ({"data_deadline_hours": 721}, "data_deadline_hours"),
        ({"provider": "Proveedor X!"}, "provider"),
    ],
)
async def test_datos_invalidos_se_rechazan_nombrando_el_campo(cambios: dict[str, Any], campo: str) -> None:
    from pack_invoicing import emisor

    tid = await _negocio()
    with pytest.raises(emisor.AjustesInvalidos) as exc:
        await _guardar(tid, cambios)
    assert campo in exc.value.campos
    assert (await _obtener(tid)).id is None  # nada se guardó


async def test_prefijo_se_normaliza_a_mayusculas_y_texto_sin_caracteres_de_control() -> None:
    tid = await _negocio()
    v, _ = await _guardar(tid, {"prefix": "fa", "legal_name": "  Tienda‮ Aurora\x00  "})
    assert v.prefix == "FA" and v.legal_name == "Tienda Aurora"


async def test_no_se_enciende_sin_datos_completos_y_lista_lo_que_falta() -> None:
    from pack_invoicing import emisor

    tid = await _negocio()
    with pytest.raises(emisor.FaltanDatos) as exc:
        await _guardar(tid, {"enabled": True})
    assert {"tax_id", "legal_name", "billing_email"} <= set(exc.value.faltan)
    assert (await _obtener(tid)).enabled is False  # el rechazo no dejó la fila a medias


async def test_con_datos_completos_se_enciende_sin_proveedor_como_comprobante_interno() -> None:
    tid = await _negocio()
    v, _ = await _guardar(tid, {**FISCALES, "enabled": True})
    assert v.enabled is True and v.document_kind == "comprobante_interno"


async def test_un_proveedor_exige_sus_credenciales_para_encender() -> None:
    from pack_invoicing import emisor

    tid = await _negocio()
    with pytest.raises(emisor.FaltanDatos) as exc:
        await _guardar(tid, {**FISCALES, "enabled": True, "provider": "proveedor_x"})
    assert "credentials" in exc.value.faltan
    v, _ = await _guardar(
        tid, {**FISCALES, "enabled": True, "provider": "proveedor_x"}, credenciales={"api_key": "clave-secreta-9876"}
    )
    assert v.document_kind == "factura_electronica"


# ------------------------------------------------------------------ credenciales selladas
async def test_las_credenciales_se_sellan_y_solo_se_muestran_sus_ultimos_caracteres() -> None:
    tid = await _negocio()
    secreto = "sk_live_super-secreto-1234"
    v, cambiados = await _guardar(
        tid, {**FISCALES, "provider": "proveedor_x"}, credenciales={"api_key": secreto, "token": "tok-abcd-5678"}
    )
    assert "credentials" in cambiados
    assert v.credential_hints == {"api_key": "…1234", "token": "…5678"}
    assert secreto not in repr(v)
    ((guardado, hints),) = await _sql(
        tid, "select secretos_cifrados, credential_hints::text from pack_invoicing_settings where tenant_id = :t", t=tid
    )
    assert guardado.startswith("gcm:v1:")
    assert secreto not in guardado and secreto not in hints and "tok-abcd-5678" not in guardado


async def test_las_credenciales_se_recuperan_solo_para_el_adaptador() -> None:
    from pack_invoicing import emisor

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _guardar(tid, {**FISCALES, "provider": "proveedor_x"}, credenciales={"api_key": "valor-original-0001"})
    async with tenant_scope(tid):
        assert await emisor.credenciales_del_proveedor() == {"api_key": "valor-original-0001"}


async def test_texto_cifrado_copiado_a_la_fila_de_otro_negocio_no_se_descifra() -> None:
    from pack_invoicing import emisor

    from core.shared.tenant import tenant_scope

    a, b = await _negocio(), await _negocio()
    await _guardar(a, {**FISCALES, "provider": "proveedor_x"}, credenciales={"api_key": "clave-de-a-0001"})
    await _guardar(b, {**FISCALES, "provider": "proveedor_x"}, credenciales={"api_key": "clave-de-b-0002"})
    ((sellado_a,),) = await _sql(a, "select secretos_cifrados from pack_invoicing_settings where tenant_id = :t", t=a)
    # El atacante con acceso a la base copia el sellado de A a la fila de B (en su propio contexto).
    await _sql(b, "update pack_invoicing_settings set secretos_cifrados = :s where tenant_id = :t", s=sellado_a, t=b)
    async with tenant_scope(b):
        with pytest.raises(RuntimeError):
            await emisor.credenciales_del_proveedor()


async def test_rotar_sin_ver_conserva_lo_guardado_y_reenviar_lo_reemplaza() -> None:
    from pack_invoicing import emisor

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _guardar(tid, {**FISCALES, "provider": "proveedor_x"}, credenciales={"api_key": "primera-clave-0001"})
    # Editar otra cosa sin reenviar el secreto: se conserva.
    await _guardar(tid, {"address": "Carrera 7 # 1-1"})
    async with tenant_scope(tid):
        assert await emisor.credenciales_del_proveedor() == {"api_key": "primera-clave-0001"}
    v, _ = await _guardar(tid, {}, credenciales={"api_key": "segunda-clave-0002"})
    assert v.credential_hints == {"api_key": "…0002"}
    async with tenant_scope(tid):
        assert await emisor.credenciales_del_proveedor() == {"api_key": "segunda-clave-0002"}


async def test_quitar_el_proveedor_borra_las_credenciales_y_vuelve_al_comprobante_interno() -> None:
    tid = await _negocio()
    await _guardar(tid, {**FISCALES, "provider": "proveedor_x"}, credenciales={"api_key": "clave-para-borrar-1"})
    v, _ = await _guardar(tid, {}, quitar_proveedor=True)
    assert v.provider is None and v.credential_hints == {} and v.document_kind == "comprobante_interno"
    ((sellado,),) = await _sql(tid, "select secretos_cifrados from pack_invoicing_settings where tenant_id = :t", t=tid)
    assert sellado is None


async def test_la_base_rechaza_un_secreto_que_no_viene_sellado() -> None:
    tid = await _negocio()
    await _guardar(tid, dict(FISCALES))
    with pytest.raises(IntegrityError):
        await _sql(tid, "update pack_invoicing_settings set secretos_cifrados = 'en-claro' where tenant_id = :t", t=tid)


# ------------------------------------------------------------------ aislamiento
async def test_dos_negocios_cada_uno_ve_y_toca_solo_su_configuracion() -> None:
    a, b = await _negocio(), await _negocio()
    await _guardar(a, {**FISCALES, "legal_name": "Negocio A"}, credenciales=None)
    await _guardar(b, {**FISCALES, "legal_name": "Negocio B", "tax_id": "800111222-3"})
    assert (await _obtener(a)).legal_name == "Negocio A"
    assert (await _obtener(b)).legal_name == "Negocio B"
    # Sin filtro explícito, la RLS deja ver solo la fila del negocio del contexto.
    assert [r[0] for r in await _sql(a, "select legal_name from pack_invoicing_settings")] == ["Negocio A"]
    # Un UPDATE del negocio A que apunta a la fila de B no toca nada.
    await _sql(a, "update pack_invoicing_settings set legal_name = 'robado' where tenant_id = :t", t=b)
    assert (await _obtener(b)).legal_name == "Negocio B"


async def test_una_sola_configuracion_por_negocio() -> None:
    tid = await _negocio()
    await _guardar(tid, dict(FISCALES))
    with pytest.raises(IntegrityError):
        await _sql(tid, "insert into pack_invoicing_settings (id, tenant_id) values (gen_random_uuid(), :t)", t=tid)


# ------------------------------------------------------------------ consecutivos
async def _siguiente(tid: uuid.UUID, prefijo: str, *, como: uuid.UUID | None = None) -> int:
    rows = await _sql(tid, "select pack_invoicing_next_seq(:t, :p)", t=como or tid, p=prefijo)
    return int(rows[0][0])


async def test_el_consecutivo_es_independiente_por_negocio_y_por_prefijo() -> None:
    a, b = await _negocio(), await _negocio()
    assert [await _siguiente(a, "CI"), await _siguiente(a, "CI"), await _siguiente(a, "CI")] == [1, 2, 3]
    assert await _siguiente(b, "CI") == 1  # otro negocio, mismo prefijo
    assert await _siguiente(a, "FA") == 1  # otro prefijo del mismo negocio abre una serie nueva
    assert await _siguiente(a, "CI") == 4


async def test_pedir_el_consecutivo_de_otro_negocio_falla_por_la_rls() -> None:
    a, b = await _negocio(), await _negocio()
    await _siguiente(b, "CI")
    with pytest.raises((IntegrityError, DBAPIError)):
        await _siguiente(a, "CI", como=b)
    assert await _siguiente(b, "CI") == 2  # el intento ajeno no movió el contador de B


async def test_el_runtime_no_puede_borrar_ni_truncar_los_contadores_ni_las_facturas() -> None:
    tid = await _negocio()
    await _siguiente(tid, "CI")
    for tabla in ("pack_invoicing_counters", "pack_invoicing_invoices", "pack_invoicing_settings"):
        with pytest.raises(DBAPIError):
            await _sql(tid, f"delete from {tabla}")


# ------------------------------------------------------------------ facturas
async def _factura(tid: uuid.UUID, **extra: Any) -> uuid.UUID:
    valores: dict[str, Any] = {
        "id": uuid.uuid4(), "t": tid, "o": uuid.uuid4(), "c": uuid.uuid4(), "pm": "efectivo_contraentrega",
        "st": "esperando_datos",
    }
    valores.update(extra)
    await _sql(
        tid,
        "insert into pack_invoicing_invoices (id, tenant_id, order_id, customer_id, payment_method, status, "
        "document_type, prefix, number, approved_by) values (:id, :t, :o, :c, :pm, :st, :dt, :px, :n, :ap)",
        **{"dt": None, "px": None, "n": None, "ap": None, **valores},
    )
    return valores["id"]


async def test_una_sola_factura_por_pedido() -> None:
    tid = await _negocio()
    pedido = uuid.uuid4()
    await _factura(tid, o=pedido)
    with pytest.raises(IntegrityError):
        await _factura(tid, o=pedido)


async def test_el_numero_del_comprobante_interno_no_se_repite_en_el_mismo_prefijo() -> None:
    tid = await _negocio()
    await _factura(tid, dt="comprobante_interno", px="CI", n=1)
    with pytest.raises(IntegrityError):
        await _factura(tid, dt="comprobante_interno", px="CI", n=1)
    await _factura(tid, dt="comprobante_interno", px="FA", n=1)  # otra serie


async def test_una_transferencia_no_se_emite_sin_aprobacion_de_una_persona() -> None:
    tid = await _negocio()
    with pytest.raises(IntegrityError):
        await _factura(tid, pm="transferencia", st="emitiendo")
    with pytest.raises(IntegrityError):
        await _factura(tid, pm="transferencia", st="emitida")
    await _factura(tid, pm="transferencia", st="emitiendo", ap=uuid.uuid4())
    await _factura(tid, pm="transferencia", st="pendiente_aprobacion")


async def test_estados_y_tipos_de_documento_son_cerrados() -> None:
    tid = await _negocio()
    with pytest.raises(IntegrityError):
        await _factura(tid, st="inventado")
    with pytest.raises(IntegrityError):
        await _factura(tid, dt="otro_documento")


async def test_las_facturas_de_otro_negocio_no_se_ven() -> None:
    a, b = await _negocio(), await _negocio()
    fid = await _factura(a)
    assert await _sql(b, "select id from pack_invoicing_invoices where id = :i", i=fid) == []
    assert len(await _sql(a, "select id from pack_invoicing_invoices where id = :i", i=fid)) == 1


# ------------------------------------------------------------------ API
async def _admin(tid: uuid.UUID, rol_en_negocio: str, *, secciones: tuple[str, ...] = ()) -> str:
    from core.admin.auth import hash_password
    from core.db.models import Admin, AdminPermission, TenantUser
    from core.db.session import get_session

    email = f"{uniq('fac01')}@example.test"
    async with get_session() as session:
        admin = Admin(email=email, password_hash=hash_password(CLAVE), role="colaborador")
        session.add(admin)
        await session.flush()
        session.add(TenantUser(tenant_id=tid, admin_id=admin.id, role=rol_en_negocio))
        for seccion in secciones:
            session.add(AdminPermission(admin_id=admin.id, section=seccion, access="write", tenant_id=tid))
    return email


async def test_api_el_propietario_lee_y_guarda_sin_ver_nunca_el_secreto(app_client, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import providers

    monkeypatch.setitem(providers._CONSTRUCTORES, "proveedor_x", lambda *_a, **_k: None)
    avisos = capturar_avisos(monkeypatch)
    tid = await _negocio()
    h = await api_headers(app_client, tid, email=await _admin(tid, "owner"), password=CLAVE)
    r = await app_client.get("/api/v1/pack/invoicing/settings", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is False and r.json()["mode"] == "aprobar" and r.json()["missing"]
    secreto = "sk_test_no-debe-salir-4321"
    r = await app_client.put(
        "/api/v1/pack/invoicing/settings",
        headers=h,
        json={**FISCALES, "provider": "proveedor_x", "credentials": {"api_key": secreto}, "mode": "automatico"},
    )
    assert r.status_code == 200, r.text
    assert secreto not in r.text and r.json()["credential_hints"] == {"api_key": "…4321"}
    assert secreto not in (await app_client.get("/api/v1/pack/invoicing/settings", headers=h)).text
    # Cambió el modo y las credenciales: el propietario recibe un aviso, sin valores.
    assert [a.event_key for a in avisos] == ["invoicing.ajustes_cambiados"]
    assert secreto not in repr(avisos)
    ((_accion, entrada),) = await _sql(
        tid, "select action, input::text from audit_log where tenant_id = :t and action = 'invoicing_settings_changed'", t=tid
    )
    assert "credentials" in entrada and secreto not in entrada and "900123456" not in entrada


async def test_api_encender_es_solo_de_master(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    dueno = await api_headers(app_client, tid, email=await _admin(tid, "owner"), password=CLAVE)
    await app_client.put("/api/v1/pack/invoicing/settings", headers=dueno, json=FISCALES)
    r = await app_client.put("/api/v1/pack/invoicing/settings", headers=dueno, json={"enabled": True})
    assert r.status_code == 403
    assert (await _obtener(tid)).enabled is False
    master = await api_headers(app_client, tid)  # admin@local
    r = await app_client.put("/api/v1/pack/invoicing/settings", headers=master, json={"enabled": True})
    assert r.status_code == 200 and r.json()["enabled"] is True


async def test_api_faltan_datos_responde_409_con_la_lista(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    master = await api_headers(app_client, tid)
    r = await app_client.put("/api/v1/pack/invoicing/settings", headers=master, json={"enabled": True})
    assert r.status_code == 409 and "tax_id" in r.json()["error"]["details"]["missing"]


async def test_api_un_colaborador_no_entra_ni_con_la_seccion_concedida(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(
        app_client, tid, email=await _admin(tid, "colaborador", secciones=("pack_invoicing:config",)), password=CLAVE
    )
    assert (await app_client.get("/api/v1/pack/invoicing/settings", headers=h)).status_code == 403
    assert (await app_client.put("/api/v1/pack/invoicing/settings", headers=h, json=FISCALES)).status_code == 403
    assert (await _obtener(tid)).id is None


async def test_api_campo_desconocido_y_datos_invalidos_se_rechazan(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid, email=await _admin(tid, "owner"), password=CLAVE)
    r = await app_client.put("/api/v1/pack/invoicing/settings", headers=h, json={"tenant_id": str(uuid.uuid4())})
    assert r.status_code == 422
    r = await app_client.put("/api/v1/pack/invoicing/settings", headers=h, json={"tax_id_type": "nit", "tax_id": "x"})
    assert r.status_code == 422 and r.json()["error"]["details"]["fields"] == {"tax_id": "formato"}
    r = await app_client.put(
        "/api/v1/pack/invoicing/settings", headers=h, json={"credentials": {"k": "v"}, "remove_provider": True}
    )
    assert r.status_code == 422
    assert (await _obtener(tid)).id is None


async def test_api_dos_negocios_no_se_ven_entre_si(app_client) -> None:  # type: ignore[no-untyped-def]
    a, b = await _negocio(), await _negocio()
    ha = await api_headers(app_client, a, email=await _admin(a, "owner"), password=CLAVE)
    hb = await api_headers(app_client, b, email=await _admin(b, "owner"), password=CLAVE)
    await app_client.put("/api/v1/pack/invoicing/settings", headers=ha, json={**FISCALES, "legal_name": "Solo de A"})
    assert (await app_client.get("/api/v1/pack/invoicing/settings", headers=hb)).json()["legal_name"] is None
    # El dueño de B no puede operar sobre el negocio A: el header de negocio ajeno se rechaza.
    r = await app_client.get("/api/v1/pack/invoicing/settings", headers={**hb, "X-Tenant-Id": str(a)})
    assert r.status_code == 403


# ------------------------------------------------------------------ activación y baja del negocio
async def test_el_pack_queda_activo_sin_fila_en_plugin_configs() -> None:
    """`requires_config = False`: sin esto el pack quedaría `detected` y el worker no registraría sus handlers."""
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    assert plugin_manager._require("pack_invoicing").requires_config is False
    async with tenant_scope(tid):
        await plugin_manager.activate("pack_invoicing")
        assert plugin_manager.is_active("pack_invoicing")
        assert await _sql(tid, "select 1 from plugin_configs where plugin_id = 'pack_invoicing'") == []


async def test_purge_tenant_borra_las_tablas_de_facturacion_del_negocio() -> None:
    """`purge_tenant` es genérico por `tenant_id`: cubre las tablas nuevas y no toca a otro negocio."""
    from _habilidades import onboard_tenant

    from core.tenants import deactivate_tenant, purge_tenant

    slug = uniq("fac01p")
    tid, _ = await onboard_tenant(name=f"P {slug}", slug=slug, packs=[], sembrar_ejemplos=False, plan="premium")
    otro = await _negocio()
    for negocio in (tid, otro):
        await _guardar(negocio, dict(FISCALES))
        await _siguiente(negocio, "CI")
        await _factura(negocio)
    await deactivate_tenant(str(tid))
    await purge_tenant(str(tid), f"ELIMINAR {slug}")
    for tabla in ("pack_invoicing_settings", "pack_invoicing_invoices", "pack_invoicing_counters"):
        assert await _sql(tid, f"select 1 from {tabla}") == []
        assert len(await _sql(otro, f"select 1 from {tabla}")) == 1


# ------------------------------------------------------------------ endurecimiento (revisión de seguridad)
async def test_cambiar_de_proveedor_sin_credenciales_borra_las_del_anterior() -> None:
    from pack_invoicing import emisor

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _guardar(tid, {**FISCALES, "provider": "proveedor_a"}, credenciales={"api_key": "secreto-de-a-0001"})
    v, cambiados = await _guardar(tid, {"provider": "proveedor_b"})
    assert "credentials" in cambiados and v.credential_hints == {} and v.provider == "proveedor_b"
    async with tenant_scope(tid):
        assert await emisor.credenciales_del_proveedor() == {}  # nunca se entregan secretos de A a B


async def test_credenciales_sin_proveedor_o_con_quitar_proveedor_se_rechazan() -> None:
    from pack_invoicing import emisor

    tid = await _negocio()
    with pytest.raises(emisor.AjustesInvalidos) as e1:
        await _guardar(tid, {}, credenciales={"api_key": "valor-suelto-0001"})
    assert e1.value.campos == {"credentials": "sin_proveedor"}
    with pytest.raises(emisor.AjustesInvalidos) as e2:
        await _guardar(tid, {"provider": "proveedor_a"}, credenciales={"k": "v-valido-0001"}, quitar_proveedor=True)
    assert "provider" in e2.value.campos or "credentials" in e2.value.campos


async def test_provider_null_quita_proveedor_y_credenciales() -> None:
    tid = await _negocio()
    await _guardar(tid, {**FISCALES, "provider": "proveedor_a"}, credenciales={"api_key": "secreto-de-a-0001"})
    v, _ = await _guardar(tid, {"provider": None})
    assert v.provider is None and v.credential_hints == {}


@pytest.mark.parametrize("campo", ["enabled", "mode", "prefix", "vat_responsible", "vat_rate", "data_deadline_hours"])
async def test_null_en_una_columna_obligatoria_se_rechaza_sin_llegar_a_la_base(campo: str) -> None:
    from pack_invoicing import emisor

    tid = await _negocio()
    with pytest.raises(emisor.AjustesInvalidos) as exc:
        await _guardar(tid, {campo: None})
    assert exc.value.campos == {campo: "requerido"}


@pytest.mark.parametrize("campo", ["mode", "prefix"])
@pytest.mark.parametrize("vacio", ["", "   ", "\u2028"])
async def test_texto_vacio_en_una_columna_obligatoria_se_rechaza_sin_llegar_a_la_base(campo: str, vacio: str) -> None:
    from pack_invoicing import emisor

    tid = await _negocio()
    with pytest.raises(emisor.AjustesInvalidos) as exc:
        await _guardar(tid, {campo: vacio})
    assert exc.value.campos == {campo: "requerido"}


async def test_api_texto_vacio_en_columna_obligatoria_responde_422(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid, email=await _admin(tid, "owner"), password=CLAVE)
    r = await app_client.put("/api/v1/pack/invoicing/settings", headers=h, json={"prefix": ""})
    assert r.status_code == 422 and r.json()["error"]["details"]["fields"] == {"prefix": "requerido"}


async def test_las_credenciales_del_request_no_salen_en_su_repr() -> None:
    from pack_invoicing.admin_api import InvoicingSettingsIn

    cuerpo = InvoicingSettingsIn(credentials={"api_key": "secreto-que-no-debe-salir"})
    assert "secreto-que-no-debe-salir" not in repr(cuerpo) and "secreto-que-no-debe-salir" not in str(cuerpo.model_dump())


async def test_un_documento_sin_tipo_se_rechaza() -> None:
    from pack_invoicing import emisor

    tid = await _negocio()
    with pytest.raises(emisor.AjustesInvalidos) as exc:
        await _guardar(tid, {"tax_id": "900123456"})
    assert exc.value.campos == {"tax_id_type": "requerido"}


@pytest.mark.parametrize(
    "credenciales",
    [
        {"api_key": "valor\r\nX-Inyectado: 1"},
        {"api_key": "valor\u2028otro-valor"},
        {"api_key\n": "valor-valido-0001"},
        {"Api-Key": "valor-valido-0001"},
        {f"k{i}": "valor-valido-0001" for i in range(21)},
        {},
    ],
)
async def test_credenciales_con_caracteres_de_control_o_demasiadas_se_rechazan(credenciales: dict[str, str]) -> None:
    from pack_invoicing import emisor

    tid = await _negocio()
    with pytest.raises(emisor.AjustesInvalidos) as exc:
        await _guardar(tid, {"provider": "proveedor_a"}, credenciales=credenciales)
    assert "credentials" in exc.value.campos


async def test_los_saltos_de_linea_solo_se_conservan_en_el_mensaje_de_entrega() -> None:
    tid = await _negocio()
    v, _ = await _guardar(
        tid, {"legal_name": "Tienda\nAurora\u2028SAS", "address": "Calle 1\nPiso 2", "delivery_message": "Hola\nGracias"}
    )
    assert v.legal_name == "TiendaAuroraSAS" and v.address == "Calle 1Piso 2"
    assert v.delivery_message == "Hola\nGracias"


async def test_la_pista_de_un_secreto_corto_no_muestra_ningun_caracter() -> None:
    tid = await _negocio()
    v, _ = await _guardar(
        tid, {"provider": "proveedor_a"}, credenciales={"pin": "123456", "api_key": "clave-larga-de-verdad-4321"}
    )
    assert v.credential_hints == {"pin": "…", "api_key": "…4321"}


async def test_reenviar_las_mismas_credenciales_no_cuenta_como_cambio(app_client, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import providers

    monkeypatch.setitem(providers._CONSTRUCTORES, "proveedor_a", lambda *_a, **_k: None)
    avisos = capturar_avisos(monkeypatch)
    tid = await _negocio()
    h = await api_headers(app_client, tid, email=await _admin(tid, "owner"), password=CLAVE)
    cuerpo = {**FISCALES, "provider": "proveedor_a", "credentials": {"api_key": "misma-clave-de-prueba-9"}}
    assert (await app_client.put("/api/v1/pack/invoicing/settings", headers=h, json=cuerpo)).status_code == 200
    antes = len(avisos)
    assert (await app_client.put("/api/v1/pack/invoicing/settings", headers=h, json=cuerpo)).status_code == 200
    assert len(avisos) == antes  # idéntico: ni auditoría ni aviso nuevos


async def test_el_get_de_la_configuracion_no_se_guarda_en_caches(app_client) -> None:  # type: ignore[no-untyped-def]
    tid = await _negocio()
    h = await api_headers(app_client, tid, email=await _admin(tid, "owner"), password=CLAVE)
    r = await app_client.get("/api/v1/pack/invoicing/settings", headers=h)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"


async def test_dos_primeras_creaciones_simultaneas_no_chocan() -> None:
    import asyncio

    tid = await _negocio()
    resultados = await asyncio.gather(
        _guardar(tid, {"legal_name": "Primera"}), _guardar(tid, {"address": "Segunda"}), return_exceptions=True
    )
    assert all(not isinstance(r, Exception) for r in resultados), resultados
    v = await _obtener(tid)
    assert v.legal_name == "Primera" and v.address == "Segunda"
    assert len(await _sql(tid, "select 1 from pack_invoicing_settings")) == 1
