"""Transferencia con QR, tipo de documento y sugerencias (ADR-0220, SPEC-59, HU-PAG-09): reglas puras y de almacenamiento."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from pack_commerce import formas_de_pago as fp

from core import almacenamiento
from core.almacenamiento.perfiles import PERFILES, StorageInvalido, validar
from core.gateway.channels.capacidades import soporta_imagenes
from core.payments import entidades
from core.payments.tipos import (
    Tipo,
    cuenta_de,
    normalizar_config,
    qr_key_de,
    qr_key_valida,
)
from core.payments.transferencia import formatear_cuentas

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
JPEG = b"\xff\xd8\xff" + b"0" * 32
WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"0" * 16
GIF = b"GIF89a" + b"0" * 16
BASE = {"entity": "Bancolombia", "accountNumber": "123-456"}
KEY = "acme/qr-pago/" + "a" * 8 + ".png"


def _t(kind: str = "transferencia", config: dict | None = None, pos: int = 0, enabled: bool = True) -> Tipo:
    return Tipo(uuid.uuid4(), kind, "x", enabled, pos, "", config or {}, False)


# ------------------------------------------------------------------ documentType
def test_document_type_se_guarda_saneado_y_es_opcional() -> None:
    assert "documentType" not in normalizar_config("transferencia", BASE)
    assert normalizar_config("transferencia", {**BASE, "documentType": "  NIT "})["documentType"] == "NIT"
    assert "documentType" not in normalizar_config("transferencia", {**BASE, "documentType": "   "})


def test_document_type_rechaza_saltos_de_linea() -> None:
    with pytest.raises(ValueError, match="saltos de línea"):
        normalizar_config("transferencia", {**BASE, "documentType": "CC\nOtra cuenta"})


def test_cuenta_de_incluye_el_tipo_de_documento_solo_si_existe() -> None:
    assert "documentType" not in cuenta_de(_t(config=BASE))
    assert cuenta_de(_t(config={**BASE, "documentType": "NIT"}))["documentType"] == "NIT"


def test_formatear_cuentas_usa_el_tipo_de_documento_o_cc_como_siempre() -> None:
    base = {"entity": "Nequi", "accountNumber": "300", "holderName": "Ana", "holderDocument": "123"}
    assert formatear_cuentas([base]).endswith("a nombre de Ana CC 123")
    assert formatear_cuentas([{**base, "documentType": "NIT"}]).endswith("a nombre de Ana NIT 123")


# ------------------------------------------------------------------ qr_key
def test_qr_key_del_cliente_en_la_config_se_descarta() -> None:
    assert "qr_key" not in normalizar_config("transferencia", {**BASE, "qr_key": KEY})
    assert "qr_key" not in normalizar_config("transferencia", {**BASE, "qr_key": "../otro/qr-pago/x.png"})


@pytest.mark.parametrize(
    "key",
    [
        "../otro/qr-pago/x.png",
        "acme/qr-pago/../../x.png",
        "/acme/qr-pago/x.png",
        "acme/qr-pago/x.gif",
        "acme/otra/x.png",
        "acme/qr-pago/sub/x.png",
        "acme\\qr-pago\\x.png",
        "acme/qr-pago/.png",
        "",
        None,
        7,
    ],
)
def test_qr_key_valida_rechaza_rutas_raras(key) -> None:
    assert qr_key_valida(key) is False


def test_qr_key_valida_exige_el_negocio_cuando_se_pide() -> None:
    assert qr_key_valida(KEY) and qr_key_valida(KEY, "acme")
    assert not qr_key_valida(KEY, "otro")


def test_qr_key_de_ignora_una_key_hostil_guardada_y_otros_kinds() -> None:
    assert qr_key_de(_t(config={**BASE, "qr_key": KEY})) == KEY
    assert qr_key_de(_t(config={**BASE, "qr_key": "../x/qr-pago/a.png"})) is None
    assert qr_key_de(_t(kind="pago_en_linea", config={"qr_key": KEY})) is None


# ------------------------------------------------------------------ perfil de almacenamiento
@pytest.mark.parametrize(("mime", "contenido"), [("image/png", PNG), ("image/jpeg", JPEG), ("image/webp", WEBP)])
def test_perfil_qr_pago_acepta_png_jpeg_webp(mime: str, contenido: bytes) -> None:
    validar(PERFILES["qr_pago"], mime, "qr", contenido)


def test_perfil_qr_pago_rechaza_gif_pdf_firma_falsa_y_tamano() -> None:
    perfil = PERFILES["qr_pago"]
    assert perfil.tenant_scoped and perfil.max_bytes == 2 * 1024 * 1024 and perfil.carpeta == "qr-pago"
    with pytest.raises(StorageInvalido):
        validar(perfil, "image/gif", "qr.gif", GIF)
    with pytest.raises(StorageInvalido):
        validar(perfil, "application/pdf", "qr.pdf", b"%PDF-1.7\n")
    with pytest.raises(StorageInvalido):  # dice PNG pero no lo es (magic bytes)
        validar(perfil, "image/png", "qr.png", b"<script>alert(1)</script>")
    with pytest.raises(StorageInvalido) as exc:
        validar(perfil, "image/png", "qr.png", PNG + b"0" * (2 * 1024 * 1024))
    assert exc.value.codigo == "muy_grande"


def test_guardar_qr_queda_en_la_carpeta_del_negocio_y_se_borra(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("core.almacenamiento.tenants_root", lambda: tmp_path)
    monkeypatch.setattr("core.almacenamiento.carpeta_del_tenant", lambda slug: tmp_path / slug)
    tipo_id = str(uuid.uuid4())
    ref = almacenamiento.guardar("qr_pago", PNG, mimetype="image/png", tenant_slug="acme", nombre_base=tipo_id)
    assert ref.key == f"acme/qr-pago/{tipo_id}.png" and qr_key_valida(ref.key, "acme")
    carpeta = almacenamiento.carpeta_de("qr_pago", "acme")
    assert almacenamiento.abrir(ref.key, dentro_de=carpeta) is not None
    assert almacenamiento.abrir(ref.key, dentro_de=almacenamiento.carpeta_de("qr_pago", "otro")) is None  # otro negocio
    almacenamiento.borrar(ref.key, dentro_de=almacenamiento.carpeta_de("qr_pago", "otro"))
    assert almacenamiento.abrir(ref.key, dentro_de=carpeta) is not None  # no borró el de otro
    almacenamiento.borrar(ref.key, dentro_de=carpeta)
    assert almacenamiento.abrir(ref.key, dentro_de=carpeta) is None


# ------------------------------------------------------------------ listas de sugerencias
def test_catalogo_de_entidades_tiene_lo_esperado_sin_repetidos() -> None:
    cat = entidades.catalogo()
    assert set(cat) == {"bancos", "billeteras", "tipos_de_cuenta", "tipos_de_documento"}
    assert {"Bancolombia", "Davivienda", "Nu"} <= set(cat["bancos"])
    assert {"Nequi", "Daviplata", "Bre-B"} <= set(cat["billeteras"])
    assert cat["tipos_de_documento"][:3] == ["CC", "NIT", "CE"]
    for lista in cat.values():
        assert len(lista) == len(set(lista)) and all(x == x.strip() and x for x in lista)


# ------------------------------------------------------------------ QR del agente (interno) y canales
def test_el_qr_no_entra_en_las_cuentas_que_se_exponen() -> None:
    con_qr = _t(config={**BASE, "qr_key": KEY})
    assert all("qr" not in k.lower() for k in fp.cuentas_desde_tipos([con_qr], None)[0])


def test_qr_del_agente_es_el_de_la_primera_cuenta_ofrecida_con_qr() -> None:
    a, b, c = _t(config=BASE, pos=1), _t(config={**BASE, "qr_key": KEY}, pos=2), _t(config={**BASE, "qr_key": "acme/qr-pago/zz.png"}, pos=3)
    assert fp.qr_desde_tipos([a, b, c], None) == KEY
    assert fp.qr_desde_tipos([a], None) is None
    assert fp.qr_desde_tipos([a, b, c], [c.id]) == "acme/qr-pago/zz.png"  # el agente solo ofrece la elegida
    assert fp.qr_desde_tipos([_t(config={**BASE, "qr_key": KEY}, enabled=False)], None) is None


def test_canales_sin_imagenes() -> None:
    assert soporta_imagenes("whatsapp") and soporta_imagenes("telegram") and soporta_imagenes("test")
    assert not soporta_imagenes("web") and not soporta_imagenes("email")
