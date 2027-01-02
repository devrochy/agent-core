"""HU-FAC-02 · proveedor de facturación: interfaz, errores estables, PDF/XML, gate del simulado y allowlist.

Sin base de datos. Las pruebas de numeración y de la API viven en `tests/integration/test_pack_invoicing_emision.py`.
"""

from __future__ import annotations

import io
from decimal import Decimal
from pathlib import Path

import pytest
from pack_invoicing import documento as d
from pack_invoicing.pdf import generar_pdf, lineas_del_documento
from pack_invoicing.providers import ProveedorNoDisponible, construir, proveedores_disponibles
from pack_invoicing.providers import base as b
from pack_invoicing.providers.red import allowlist_invalida, host_exacto_valido
from pack_invoicing.providers.simulado import ProveedorSimulado
from pack_invoicing.xml import generar_xml
from pypdf import PdfReader

RAIZ = Path(__file__).resolve().parents[1]


def _doc(tipo: str = d.COMPROBANTE_INTERNO, **extra) -> d.Documento:  # type: ignore[no-untyped-def]
    base = {
        "invoice_id": "11111111-1111-1111-1111-111111111111",
        "intento": 1,
        "document_type": tipo,
        "issued_at": "2026-12-02T10:00:00-05:00",
        "currency": "COP",
        "emisor": d.Parte("nit", "900123456", "Tienda Ejemplo SAS", "No responsable de IVA", "Calle 1 # 2-3", "f@e.co"),
        "cliente": d.Parte("cc", "1020304050", "Ana Pérez", None, None, "ana@correo.co"),
        "renglones": (d.Renglon("Camiseta azul", Decimal("2"), Decimal("50000.00"), Decimal("100000.00")),),
        "subtotal": Decimal("100000.00"),
        "total": Decimal("100000.00"),
        "prefix": "CI",
        "number": "7",
    }
    base.update(extra)
    return d.Documento(**base)  # type: ignore[arg-type]


def _texto_pdf(contenido: bytes) -> str:
    return "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(contenido)).pages)


# ── Claves de prueba del simulado (HU-QA-23) ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("clave", "codigo"), [("rechazo", b.RECHAZO_DIAN), ("CAIDO", b.PROVEEDOR_NO_DISPONIBLE)])
async def test_las_claves_de_prueba_fuerzan_el_resultado_al_emitir(clave: str, codigo: str) -> None:
    proveedor = ProveedorSimulado({"api_key": clave})
    assert (await proveedor.validar_credenciales()).ok is True  # son credenciales válidas: el fallo es al emitir
    with pytest.raises(b.ErrorProveedor) as exc:
        await proveedor.emitir(_doc(d.SIMULADO))  # falla antes de numerar: no necesita sesión ni consume consecutivo
    assert exc.value.codigo == codigo


def test_solo_el_rechazo_es_definitivo_y_el_proveedor_caido_se_reintenta() -> None:
    assert b.RECHAZO_DIAN in b.RECHAZOS_DEFINITIVOS
    assert b.PROVEEDOR_NO_DISPONIBLE not in b.RECHAZOS_DEFINITIVOS


# ── Interfaz ────────────────────────────────────────────────────────────────────────────────────────────────────


def test_el_simulado_cumple_la_interfaz_del_proveedor() -> None:
    assert isinstance(ProveedorSimulado({"api_key": "x"}), b.FacturacionProvider)
    for metodo in ("validar_credenciales", "emitir", "consultar", "descargar_pdf", "descargar_xml"):
        assert callable(getattr(b.FacturacionProvider, metodo))


def test_la_llave_de_idempotencia_es_factura_e_intento() -> None:
    assert _doc().llave == "11111111-1111-1111-1111-111111111111:1"
    assert _doc(intento=2).llave.endswith(":2")


# ── Errores estables y respuestas inesperadas ───────────────────────────────────────────────────────────────────


def test_un_codigo_fuera_del_vocabulario_se_vuelve_proveedor_no_disponible() -> None:
    assert b.ErrorProveedor("algo_raro").codigo == b.PROVEEDOR_NO_DISPONIBLE
    for codigo in b.CODIGOS:
        assert b.ErrorProveedor(codigo).codigo == codigo


def test_el_error_no_lleva_el_cuerpo_ni_en_str_ni_en_repr() -> None:
    err = b.ErrorProveedor(b.RECHAZO_DIAN, http_status=422, provider_document_id="abc-123")
    assert str(err) == "rechazo_dian"
    assert "abc-123" not in repr(err) and err.http_status == 422 and err.provider_document_id == "abc-123"
    # Un id con datos del cliente (espacios, correo) no se adopta como id del proveedor.
    assert b.ErrorProveedor(b.RECHAZO_DIAN, provider_document_id="Ana Pérez ana@correo.co").provider_document_id is None


BUENA = {"status": "accepted", "id": "doc-1", "number": "SETP990000001", "issuer_tax_id": "900123456"}


def test_una_respuesta_buena_se_interpreta() -> None:
    r = b.interpretar_emision(BUENA, nit_del_negocio="900123456")
    assert (r.provider_document_id, r.number) == ("doc-1", "SETP990000001")


@pytest.mark.parametrize(
    "respuesta",
    [
        None,
        [],
        {},
        {"status": "queued", "id": "doc-1", "number": "1"},
        {"status": "accepted"},
        {"status": "accepted", "id": "doc-1", "number": ""},
        {"status": "accepted", "id": "doc-1", "number": "   "},
        {"status": "accepted", "id": "", "number": "1"},
        {"status": "accepted", "id": "doc 1 con espacios", "number": "1"},
        {"status": "accepted", "id": 5, "number": 1},
        {"status": "rejected", "id": "doc-1", "message": "Ana Pérez ana@correo.co NIT 123 inválido"},
    ],
)
def test_una_respuesta_inesperada_nunca_produce_emitida(respuesta) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(b.ErrorProveedor) as exc:
        b.interpretar_emision(respuesta, nit_del_negocio="900123456")
    assert exc.value.codigo in {b.PROVEEDOR_NO_DISPONIBLE, b.RECHAZO_DIAN}
    assert "Ana" not in str(exc.value) and "ana@" not in repr(exc.value)


def test_un_estado_desconocido_o_un_numero_vacio_caen_en_proveedor_no_disponible() -> None:
    for resp in ({"status": "queued", "id": "x", "number": "1"}, {"status": "accepted", "id": "x", "number": ""}):
        with pytest.raises(b.ErrorProveedor) as exc:
            b.interpretar_emision(resp, nit_del_negocio="900123456")
        assert exc.value.codigo == b.PROVEEDOR_NO_DISPONIBLE


def test_un_documento_de_otro_emisor_es_proveedor_inconsistente() -> None:
    for nit in ("800999888", None):
        resp = {**BUENA, "issuer_tax_id": nit}
        with pytest.raises(b.ErrorProveedor) as exc:
            b.interpretar_emision(resp, nit_del_negocio="900123456")
        assert exc.value.codigo == b.PROVEEDOR_INCONSISTENTE


def test_el_rechazo_conserva_solo_codigo_estado_http_e_id() -> None:
    with pytest.raises(b.ErrorProveedor) as exc:
        b.interpretar_emision({"status": "rejected", "id": "doc-9", "detail": "x" * 500}, nit_del_negocio="900123456", http_status=422)
    e = exc.value
    assert (e.codigo, e.http_status, e.provider_document_id) == (b.RECHAZO_DIAN, 422, "doc-9")
    assert set(vars(e)) <= {"codigo", "http_status", "provider_document_id"}


def test_las_credenciales_ocultas_no_muestran_valores() -> None:
    c = b.CredencialesOcultas({"api_key": "secreto-muy-largo-123456"})
    assert "secreto" not in repr(c) and "secreto" not in str(c) and c["api_key"].startswith("secreto")
    assert "secreto" not in repr(ProveedorSimulado({"api_key": "secreto-muy-largo-123456"}))


# ── PDF y XML ───────────────────────────────────────────────────────────────────────────────────────────────────


def test_el_comprobante_interno_lleva_la_leyenda_y_no_se_llama_factura() -> None:
    pdf = generar_pdf(_doc())
    assert pdf.startswith(b"%PDF-")
    texto = _texto_pdf(pdf)
    assert d.LEYENDA_INTERNO.lower() in texto.lower()
    assert "CI-7" in texto and "Camiseta azul" in texto and "$ 100.000" in texto
    assert "factura de venta" not in texto.lower()


def test_el_simulado_lleva_la_marca_de_prueba_y_sin_valor() -> None:
    texto = _texto_pdf(generar_pdf(_doc(d.SIMULADO, prefix="SIM")))
    assert d.MARCA_SIMULADO in texto and "SIM-7" in texto


def test_el_pdf_se_lee_como_lo_leeria_el_comprador() -> None:
    final = d.Parte("cc", "222222222222", "Consumidor final", "consumidor_final")
    doc = _doc(cliente=final, issued_at="2026-12-29T00:29:01.187284+00:00", total=Decimal("1234567.50"))
    lineas = lineas_del_documento(doc)
    assert "Fecha: 28/12/2026 19:29" in lineas  # la noche del 28 en Colombia, aunque en UTC ya sea 29
    assert "TOTAL: $ 1.234.567,50" in lineas and "2 x $ 50.000 = $ 100.000" in lineas
    assert not any("consumidor_final" in linea for linea in lineas)
    assert "Régimen: No responsable de IVA" in lineas  # el del emisor sí es texto del negocio
    assert "Fecha: 29/12/2026 01:29" in lineas_del_documento(_doc(issued_at=doc.issued_at, zona="Europe/Madrid"))
    assert "TOTAL: 20,00 USD" in lineas_del_documento(_doc(currency="USD", total=Decimal("20")))
    assert "Fecha: sin fecha" in lineas_del_documento(_doc(issued_at="sin fecha"))


def test_texto_hostil_no_rompe_el_pdf_ni_inyecta_objetos() -> None:
    hostil = "Ana ) Tj /Action << /S /JavaScript /JS (app.alert(1)) >> (\x00‮\\"
    doc = _doc(cliente=d.Parte("cc", "1", hostil, None, hostil, "a@b.co"), renglones=(d.Renglon(hostil * 5, Decimal(1), Decimal(1), Decimal(1)),))
    pdf = generar_pdf(doc)
    lector = PdfReader(io.BytesIO(pdf))  # parsea sin error
    assert len(lector.pages) >= 1
    raiz = lector.trailer["/Root"]
    for accion in ("/OpenAction", "/AA", "/Names", "/AcroForm"):
        assert accion not in raiz
    assert all("/Annots" not in pagina for pagina in lector.pages)
    assert b"/Type /Catalog" in pdf and pdf.count(b"/Type /Page ") == len(lector.pages)
    assert "\x00" not in "".join(lineas_del_documento(doc))


def test_un_documento_largo_se_reparte_en_paginas() -> None:
    renglones = tuple(d.Renglon(f"Producto {i}", Decimal(1), Decimal(1), Decimal(1)) for i in range(120))
    assert len(PdfReader(io.BytesIO(generar_pdf(_doc(renglones=renglones)))).pages) >= 3


def test_el_xml_escapa_y_no_admite_entidades() -> None:
    from xml.etree import ElementTree

    from core.almacenamiento.perfiles import MIME_XML, StorageInvalido, perfil, validar

    doc = _doc(d.SIMULADO, cliente=d.Parte("cc", "1", "<script>&amp;</script> ]]>", None, None, None))
    xml = generar_xml(doc)
    raiz = ElementTree.fromstring(xml)
    assert validar(perfil("factura"), MIME_XML, None, xml)[0] == MIME_XML
    with pytest.raises(StorageInvalido):
        validar(perfil("factura"), MIME_XML, None, b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x "y">]><a>&x;</a>')
    assert raiz.find("cliente/name").text == "<script>&amp;</script> ]]>"  # type: ignore[union-attr]
    assert b"<!DOCTYPE" not in xml and b"<!ENTITY" not in xml


# ── Archivos: perfil `factura` ──────────────────────────────────────────────────────────────────────────────────


def test_el_perfil_factura_es_por_negocio_sin_retencion_y_acepta_pdf_y_xml() -> None:
    from core.almacenamiento.perfiles import MIME_PDF, MIME_XML, perfil

    p = perfil("factura")
    assert p.tenant_scoped is True and p.retencion_dias is None and p.mimes == {MIME_PDF, MIME_XML}


@pytest.mark.parametrize("contenido", [b"<!DOCTYPE x [<!ENTITY a 'b'>]><x>&a;</x>", b"no es xml", b"<a><b></a>", b"%PDF-1.4"])
def test_el_perfil_factura_rechaza_xml_malo_o_con_entidades(contenido: bytes) -> None:
    from core.almacenamiento.perfiles import MIME_XML, StorageInvalido, perfil, validar

    with pytest.raises(StorageInvalido):
        validar(perfil("factura"), MIME_XML, "f.xml", contenido)


def test_el_perfil_factura_acepta_un_xml_y_un_pdf_validos() -> None:
    from core.almacenamiento.perfiles import perfil, validar

    assert validar(perfil("factura"), "application/xml", None, generar_xml(_doc(d.SIMULADO)))[1] == ".xml"
    assert validar(perfil("factura"), "application/pdf", None, generar_pdf(_doc()))[1] == ".pdf"


def test_el_enlace_de_una_factura_nunca_pasa_de_24_horas() -> None:
    from pack_invoicing import archivos

    from core.almacenamiento import firmas

    token = archivos.enlace("acme", "acme/facturas/x.pdf", ttl_s=10**9).rsplit("/", 1)[1]
    assert firmas.verificar(token) == "acme/facturas/x.pdf"
    assert firmas.verificar(token, ahora=__import__("time").time() + archivos.ENLACE_TTL_S + 60) is None


# ── Gate del simulado ───────────────────────────────────────────────────────────────────────────────────────────


def test_la_bandera_del_simulado_viene_apagada() -> None:
    from core.config import Settings

    assert Settings.model_fields["facturacion_simulada_permitida"].default is False


def test_la_bandera_solo_se_lee_en_un_modulo_del_core() -> None:
    permitidos = {RAIZ / "core" / "config.py", RAIZ / "core" / "shared" / "facturacion_simulada.py"}
    culpables = []
    for carpeta in ("core", "packages", "plugins", "cli"):
        for archivo in (RAIZ / carpeta).rglob("*.py"):
            if archivo in permitidos:
                continue
            texto = archivo.read_text(encoding="utf-8", errors="ignore")
            if "facturacion_simulada_permitida" in texto or "FACTURACION_SIMULADA_PERMITIDA" in texto:
                culpables.append(str(archivo.relative_to(RAIZ)))
    assert culpables == []


@pytest.mark.parametrize("permitido", [True, False])
def test_el_simulado_solo_se_ofrece_y_se_construye_donde_esta_permitido(monkeypatch, permitido: bool) -> None:  # type: ignore[no-untyped-def]
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "facturacion_simulada_permitida", permitido)
    assert ("simulado" in proveedores_disponibles()) is permitido
    if permitido:
        assert construir("simulado", {"api_key": "x"}) is not None
    else:
        with pytest.raises(ProveedorNoDisponible):
            construir("simulado", {"api_key": "x"})
    with pytest.raises(ProveedorNoDisponible):
        construir("no_existe", {})


# ── Salida a red ────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("host", ["api.proveedor.com", "facturacion.proveedor.com.co", "sandbox-api.alegra.com"])
def test_hosts_exactos_validos(host: str) -> None:
    assert host_exacto_valido(host)


@pytest.mark.parametrize(
    "host",
    ["*.proveedor.com", ".proveedor.com", "com", "co", "com.co", "herokuapp.com", "mi-app.herokuapp.com", "x.vercel.app",
     "https://api.proveedor.com", "api.proveedor.com:443", "api.proveedor.com/v1", "10.0.0.1", "localhost", "API.Proveedor.com", ""],
)  # fmt: skip
def test_hosts_que_no_son_exactos_se_rechazan(host: str) -> None:
    assert not host_exacto_valido(host)
    assert allowlist_invalida([host]) == [host]


def test_la_allowlist_del_pack_no_tiene_dominios_compartidos() -> None:
    import tomllib

    config = tomllib.loads((RAIZ / "packages" / "pack-invoicing" / "pyproject.toml").read_text())
    red = config["tool"]["agent_core"]["plugin"]["network"]
    assert allowlist_invalida(list(red)) == []


def test_el_ssrf_de_scopedhttp_rechaza_ip_privada_y_sufijo_enganoso() -> None:
    import httpx

    from core.mcp.types import ScopedHttp

    http = ScopedHttp(["api.proveedor.com"])
    assert http._allowed_host(httpx.URL("https://api.proveedor.com/x")) == "api.proveedor.com"
    for url in (
        "https://api.proveedor.com.attacker.net/x",
        "https://evil.proveedor.com.attacker.net/x",
        "https://127.0.0.1/x",
        "https://169.254.169.254/x",
        "https://10.1.2.3/x",
        "https://localhost/x",
        "https://[::1]/x",
    ):
        assert http._allowed_host(httpx.URL(url)) is None, url


def test_sin_el_nit_del_negocio_no_se_adopta_el_documento() -> None:
    for nit in (None, ""):
        with pytest.raises(b.ErrorProveedor) as exc:
            b.interpretar_emision(BUENA, nit_del_negocio=nit)  # type: ignore[arg-type]
        assert exc.value.codigo == b.PROVEEDOR_INCONSISTENTE


@pytest.mark.parametrize("prefijo", ["X" * 11, "A B", "A\u202eB", 5, "\x00"])
def test_un_prefijo_raro_del_proveedor_no_se_adopta(prefijo) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(b.ErrorProveedor) as exc:
        b.interpretar_emision({**BUENA, "prefix": prefijo}, nit_del_negocio="900123456")
    assert exc.value.codigo == b.PROVEEDOR_NO_DISPONIBLE


def test_el_texto_con_sustitutos_o_no_caracteres_no_rompe_el_xml_ni_el_pdf() -> None:
    from xml.etree import ElementTree

    hostil = "Ana\ud800 Pérez\uffff\ufffe"
    doc = _doc(d.SIMULADO, cliente=d.Parte("cc", "1", hostil, None, hostil, None))
    ElementTree.fromstring(generar_xml(doc))
    assert len(PdfReader(io.BytesIO(generar_pdf(doc))).pages) == 1
    assert d.limpio(hostil) == "Ana Pérez"


def test_el_enlace_solo_firma_archivos_de_factura_del_propio_negocio() -> None:
    from pack_invoicing import archivos

    for key in ("otro/facturas/x.pdf", "acme/productos/x.png", "acme/facturas/../../otro/x.pdf", "/acme/facturas/x.pdf", ""):
        with pytest.raises(ValueError):
            archivos.enlace("acme", key)
