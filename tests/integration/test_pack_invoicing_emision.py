"""ADR-0221 · HU-FAC-02 · emisor interno, simulado y «Probar conexión» contra la BD real (rol `app_runtime`, RLS).

- 50 comprobantes emitidos a la vez salen consecutivos, únicos y sin huecos; un reintento que no confirma no gasta número.
- El simulado numera con su propio prefijo `SIM` y su contador; el comprobante interno no puede usar `SIM`.
- Dos negocios que emiten en paralelo cada uno recibe solo sus credenciales y su numeración.
- El PDF y el XML se guardan con el perfil `factura` y nombre aleatorio, y se descargan por enlace firmado.
- «Probar conexión»: valida sin guardar nada ni consumir número, no deja el secreto en logs y tiene límite por negocio.
"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import os
import uuid
from decimal import Decimal
from typing import Any

import pytest
from _api_helpers import api_headers, uniq
from pack_invoicing import documento as d
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

CLAVE = "Clave-de-prueba-123"


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("fac02")
    tid, _ = await onboard_tenant(name=f"F {slug}", slug=slug, packs=[], sembrar_ejemplos=False, plan="premium")
    return tid


async def _admin(tid: uuid.UUID, rol_en_negocio: str) -> str:
    from core.admin.auth import hash_password
    from core.db.models import Admin, TenantUser
    from core.db.session import get_session

    email = f"{uniq('fac02')}@example.test"
    async with get_session() as session:
        admin = Admin(email=email, password_hash=hash_password(CLAVE), role="colaborador")
        session.add(admin)
        await session.flush()
        session.add(TenantUser(tenant_id=tid, admin_id=admin.id, role=rol_en_negocio))
    return email


def _doc(tipo: str = d.COMPROBANTE_INTERNO, **extra: Any) -> d.Documento:
    base: dict[str, Any] = {
        "invoice_id": str(uuid.uuid4()),
        "intento": 1,
        "document_type": tipo,
        "issued_at": "2026-12-02T10:00:00-05:00",
        "currency": "COP",
        "emisor": d.Parte("nit", "900123456", "Tienda Ejemplo SAS", "No responsable de IVA", "Calle 1", "f@e.test"),
        "cliente": d.Parte("cc", "1020304050", "Ana Pérez", None, None, "ana@correo.test"),
        "renglones": (d.Renglon("Camiseta", Decimal("1"), Decimal("1000.00"), Decimal("1000.00")),),
        "subtotal": Decimal("1000.00"),
        "total": Decimal("1000.00"),
        "prefix": "CI",
    }
    base.update(extra)
    return d.Documento(**base)


async def _emitir_y_confirmar(tid: uuid.UUID, doc: d.Documento) -> int:
    """Una emisión por su propia transacción, como la hará el servicio: numera y confirma."""
    from pack_invoicing.interno import emitir_interno

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            return (await emitir_interno(doc, session=session)).numero


# ------------------------------------------------------------------ numeración
async def test_cincuenta_comprobantes_simultaneos_son_consecutivos_unicos_y_sin_huecos() -> None:
    tid = await _negocio()
    numeros = await asyncio.gather(*[_emitir_y_confirmar(tid, _doc()) for _ in range(50)])
    assert sorted(numeros) == list(range(1, 51))


async def test_un_reintento_que_no_confirma_no_consume_numero() -> None:
    from pack_invoicing.interno import emitir_interno

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    assert await _emitir_y_confirmar(tid, _doc()) == 1
    with pytest.raises(RuntimeError):
        async with tenant_scope(tid):
            async with get_session() as session:
                assert (await emitir_interno(_doc(), session=session)).numero == 2
                raise RuntimeError("la factura se descartó antes de confirmar")
    assert await _emitir_y_confirmar(tid, _doc()) == 2  # el 2 no se perdió


async def test_cada_negocio_y_cada_prefijo_numeran_por_su_lado() -> None:
    a, b = await _negocio(), await _negocio()
    assert await _emitir_y_confirmar(a, _doc()) == 1
    assert await _emitir_y_confirmar(a, _doc()) == 2
    assert await _emitir_y_confirmar(b, _doc()) == 1
    assert await _emitir_y_confirmar(a, _doc(prefix="XY")) == 1


async def test_el_comprobante_interno_no_puede_usar_el_prefijo_del_simulado_ni_otro_tipo() -> None:
    from pack_invoicing.interno import emitir_interno

    tid = await _negocio()
    for malo in (_doc(prefix="SIM"), _doc(prefix="sim"), _doc(prefix=None), _doc(d.SIMULADO), _doc(d.FACTURA_ELECTRONICA)):
        with pytest.raises(ValueError):
            await _emitir_interno_en(tid, emitir_interno, malo)


async def _emitir_interno_en(tid: uuid.UUID, funcion, doc):  # type: ignore[no-untyped-def]
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await funcion(doc)


async def test_emitir_interno_devuelve_pdf_con_leyenda_y_numero_sin_salir_a_red(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import socket

    from pack_invoicing.interno import emitir_interno
    from pypdf import PdfReader

    def _sin_red(*_a: object, **_k: object) -> None:
        raise AssertionError("el emisor interno no sale a red")

    monkeypatch.setattr(socket.socket, "connect", _sin_red)
    tid = await _negocio()
    emitido = await _emitir_interno_en(tid, emitir_interno, _doc())
    texto = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(emitido.pdf)).pages)
    assert emitido.numero == 1 and d.LEYENDA_INTERNO.lower() in texto.lower() and "CI-1" in texto


# ------------------------------------------------------------------ simulado
async def test_el_simulado_numera_con_su_prefijo_y_contador_propios(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing.providers import construir

    from core.config import get_settings
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    monkeypatch.setattr(get_settings(), "facturacion_simulada_permitida", True)
    tid = await _negocio()
    assert await _emitir_y_confirmar(tid, _doc()) == 1  # CI-1
    async with tenant_scope(tid):
        async with get_session() as session:
            adaptador = construir("simulado", {"api_key": "ok"}, session=session)
            r1 = await adaptador.emitir(_doc(d.SIMULADO, prefix="CI"))
            r2 = await adaptador.emitir(_doc(d.SIMULADO))
    assert (r1.prefix, r1.number, r2.number) == ("SIM", "1", "2")
    assert r1.provider_document_id != r2.provider_document_id
    pdf, xml = adaptador.archivos(_doc(d.SIMULADO), r1)  # type: ignore[attr-defined]
    assert pdf.startswith(b"%PDF-") and b"<numero>1</numero>" in xml
    assert await _emitir_y_confirmar(tid, _doc()) == 2  # el contador CI siguió el suyo


async def test_el_provider_document_id_del_simulado_sale_de_la_llave(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing.providers.simulado import ProveedorSimulado

    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "facturacion_simulada_permitida", True)

    doc = _doc(d.SIMULADO)
    # No hay estado de módulo: la misma llave da el mismo id aunque sea otro adaptador.
    ids = set()
    for _ in range(2):
        tid = await _negocio()
        from core.db.session import get_session
        from core.shared.tenant import tenant_scope

        async with tenant_scope(tid):
            async with get_session() as session:
                ids.add((await ProveedorSimulado({"api_key": "k"}, session=session).emitir(doc)).provider_document_id)
    assert len(ids) == 1
    assert (await ProveedorSimulado({"api_key": "k"}).consultar(doc)).encontrado is False


# ------------------------------------------------------------------ aislamiento de adaptadores
async def test_dos_negocios_en_paralelo_reciben_solo_sus_credenciales(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import emisor
    from pack_invoicing.providers import construir

    from core.config import get_settings
    from core.shared.tenant import tenant_scope

    monkeypatch.setattr(get_settings(), "facturacion_simulada_permitida", True)
    a, b = await _negocio(), await _negocio()
    for tid, clave in ((a, "clave-de-A-0001"), (b, "clave-de-B-0002")):
        async with tenant_scope(tid):
            await emisor.guardar({"provider": "simulado"}, credenciales={"api_key": clave})

    async def construido(tid: uuid.UUID) -> Any:
        async with tenant_scope(tid):
            await asyncio.sleep(0)
            return construir("simulado", await emisor.credenciales_del_proveedor())

    adaptadores = await asyncio.gather(*(construido(t) for t in (a, b, a, b, a, b)))
    claves = [x._credenciales["api_key"] for x in adaptadores]  # type: ignore[attr-defined]
    assert claves == ["clave-de-A-0001", "clave-de-B-0002"] * 3
    assert adaptadores[0] is not adaptadores[2]  # nada se reutiliza entre llamadas


# ------------------------------------------------------------------ archivos
async def _en(tid: uuid.UUID, corrutina):  # type: ignore[no-untyped-def]
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await corrutina


async def test_pdf_y_xml_se_guardan_con_nombre_aleatorio_y_se_sirven_por_enlace_firmado(app_client) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import archivos
    from pack_invoicing.pdf import generar_pdf
    from pack_invoicing.xml import generar_xml

    tid = await _negocio()
    from core.shared.tenant import tenant_slug

    slug = await tenant_slug(tid)
    assert slug
    doc = dataclasses.replace(_doc(d.SIMULADO), number="987654", prefix="SIM")
    ref_pdf = await _en(tid, archivos.guardar_pdf(generar_pdf(doc)))
    ref_xml = await _en(tid, archivos.guardar_xml(generar_xml(doc)))
    for ref in (ref_pdf, ref_xml):
        assert ref.key.startswith(f"{slug}/facturas/")
        nombre = ref.key.rsplit("/", 1)[1]
        assert "987654" not in nombre and "Ana" not in nombre and "Perez" not in nombre
    r = await app_client.get("/api/v1" + archivos.enlace(slug, ref_pdf.key).split("/api/v1", 1)[1])
    assert r.status_code == 200 and r.content.startswith(b"%PDF-")
    assert r.headers["content-disposition"] == 'attachment; filename="documento.pdf"' and r.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in r.headers["cache-control"]
    r = await app_client.get("/api/v1" + archivos.enlace(slug, ref_xml.key).split("/api/v1", 1)[1])
    assert r.status_code == 200 and b"<numero>987654</numero>" in r.content


# ------------------------------------------------------------------ Probar conexión
async def test_probar_conexion_no_guarda_nada_ni_consume_numero_ni_filtra_el_secreto(app_client, monkeypatch, caplog) -> None:  # type: ignore[no-untyped-def]
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "facturacion_simulada_permitida", True)
    tid = await _negocio()
    h = await api_headers(app_client, tid, email=await _admin(tid, "owner"), password=CLAVE)
    secreto = "sk_test_secreto-que-no-debe-aparecer-9999"
    url = "/api/v1/pack/invoicing/settings/test-connection"
    r = await app_client.post(url, headers=h, json={"provider": "simulado", "credentials": {"api_key": secreto}})
    assert r.status_code == 200 and r.json() == {"ok": True, "code": None}
    r = await app_client.post(url, headers=h, json={"provider": "simulado", "credentials": {"api_key": "invalida"}})
    assert r.json()["ok"] is False and r.json()["code"] == "credenciales_invalidas"
    assert secreto not in r.text and secreto not in caplog.text
    # No quedó fila de configuración, ni contador, ni facturas.
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            for tabla in ("settings", "counters", "invoices"):
                n = (await session.execute(text(f"select count(*) from pack_invoicing_{tabla}"))).scalar_one()
                assert n == 0, tabla


async def test_probar_conexion_con_un_proveedor_que_no_existe_o_el_simulado_apagado(app_client, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "facturacion_simulada_permitida", False)
    tid = await _negocio()
    h = await api_headers(app_client, tid, email=await _admin(tid, "owner"), password=CLAVE)
    url = "/api/v1/pack/invoicing/settings/test-connection"
    for proveedor in ("simulado", "no_existe"):
        r = await app_client.post(url, headers=h, json={"provider": proveedor, "credentials": {"api_key": "x"}})
        assert r.status_code == 200 and r.json()["code"] == "proveedor_no_disponible"
    r = await app_client.post(url, headers=h, json={"provider": "simulado"})  # sin credenciales guardadas ni enviadas
    assert r.json()["code"] in {"sin_credenciales", "proveedor_no_disponible"}


async def test_probar_conexion_tiene_limite_por_negocio_y_es_solo_del_propietario(app_client, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "facturacion_simulada_permitida", True)
    a, b = await _negocio(), await _negocio()
    ha = await api_headers(app_client, a, email=await _admin(a, "owner"), password=CLAVE)
    hb = await api_headers(app_client, b, email=await _admin(b, "owner"), password=CLAVE)
    hc = await api_headers(app_client, a, email=await _admin(a, "colaborador"), password=CLAVE)
    url = "/api/v1/pack/invoicing/settings/test-connection"
    cuerpo = {"provider": "simulado", "credentials": {"api_key": "ok"}}
    codigos = [(await app_client.post(url, headers=ha, json=cuerpo)).status_code for _ in range(7)]
    assert codigos[:5] == [200] * 5 and codigos[5:] == [429, 429]
    assert (await app_client.post(url, headers=hb, json=cuerpo)).status_code == 200  # el límite es por negocio
    assert (await app_client.post(url, headers=hc, json=cuerpo)).status_code == 403
    extra = await app_client.post(url, headers=hb, json={**cuerpo, "url": "https://evil.example"})
    assert extra.status_code == 422  # el negocio no puede escribir una URL


async def test_el_simulado_no_numera_donde_no_esta_permitido(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing.interno import emitir_simulado_numerado

    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "facturacion_simulada_permitida", False)
    tid = await _negocio()
    with pytest.raises(ValueError):
        await _emitir_interno_en(tid, emitir_simulado_numerado, _doc(d.SIMULADO))


async def test_probar_no_manda_credenciales_de_un_proveedor_a_otro_ni_con_caracteres_de_control(app_client, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from pack_invoicing import emisor

    from core.config import get_settings
    from core.shared.tenant import tenant_scope

    monkeypatch.setattr(get_settings(), "facturacion_simulada_permitida", True)
    tid = await _negocio()
    async with tenant_scope(tid):
        await emisor.guardar({"provider": "simulado"}, credenciales={"api_key": "clave-guardada-0001"})
    h = await api_headers(app_client, tid, email=await _admin(tid, "owner"), password=CLAVE)
    url = "/api/v1/pack/invoicing/settings/test-connection"
    assert (await app_client.post(url, headers=h, json={"provider": "simulado"})).json()["ok"] is True
    otro = await app_client.post(url, headers=h, json={"provider": "otro_proveedor"})
    assert otro.json() == {"ok": False, "code": "sin_credenciales"}
    r = await app_client.post(url, headers=h, json={"provider": "simulado", "credentials": {"api_key": "x\r\nX-Evil: 1"}})
    assert r.json() == {"ok": False, "code": "credenciales_invalidas"}


async def test_guardar_un_proveedor_que_no_esta_disponible_responde_422(app_client, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "facturacion_simulada_permitida", False)
    tid = await _negocio()
    h = await api_headers(app_client, tid, email=await _admin(tid, "owner"), password=CLAVE)
    r = await app_client.put("/api/v1/pack/invoicing/settings", headers=h, json={"provider": "simulado"})
    assert r.status_code == 422 and r.json()["error"]["details"]["fields"] == {"provider": "no_disponible"}
