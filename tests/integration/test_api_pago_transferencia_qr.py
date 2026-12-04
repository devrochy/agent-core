"""QR y tipo de documento de la cuenta de transferencia (ADR-0220, SPEC-59, HU-PAG-09).

- `GET /pack/payments/types/catalogo`: sugerencias estáticas, solo para quien entra a Configuración.
- `PUT|GET|DELETE /pack/payments/types/{id}/qr`: subir, ver (URL firmada de corta vida) y quitar el QR; solo propietario o master
  escriben (como todo lo que mueve dinero); el archivo vive en la carpeta del negocio y un negocio no toca el de otro.
- La `config` pública nunca trae la key del archivo; editar la cuenta conserva el QR y un `qr_key` del cliente se ignora.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from _api_helpers import ADMIN_EMAIL, api_headers, uniq
from test_api_tipos_de_pago import _gestor_con_settings

pytestmark = [
    pytest.mark.aislamiento,  # aislamiento entre negocios del archivo del QR
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

TIPOS = "/api/v1/pack/payments/types"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64
JPEG = b"\xff\xd8\xff" + b"0" * 64
GIF = b"GIF89a" + b"0" * 64
CUENTA = {"entity": "Bancolombia", "accountNumber": "123-456", "documentType": "NIT", "holderDocument": "900123"}


async def _negocio() -> tuple[uuid.UUID, str]:
    from _habilidades import onboard_tenant

    slug = uniq("api-qr")
    tid, _ = await onboard_tenant(
        name=f"API qr {slug}", slug=slug, admin_email=ADMIN_EMAIL, plan="empresarial", sembrar_ejemplos=False
    )
    return tid, slug


async def _transferencia(app_client, h: dict[str, str]) -> dict[str, Any]:
    r = await app_client.post(TIPOS, headers=h, json={"kind": "transferencia", "nombre": "Bancolombia", "config": CUENTA})
    assert r.status_code == 201, r.text
    return r.json()


def _subir(app_client, h, tipo_id: str, contenido: bytes = PNG, nombre: str = "qr.png", mime: str = "image/png"):
    return app_client.put(f"{TIPOS}/{tipo_id}/qr", headers=h, files={"file": (nombre, contenido, mime)})


def _en_disco(slug: str, nombre: str) -> bool:
    from core import almacenamiento

    return almacenamiento.abrir(f"{slug}/qr-pago/{nombre}", dentro_de=almacenamiento.carpeta_de("qr_pago", slug)) is not None


async def test_catalogo_de_sugerencias_para_quien_configura_y_no_para_anonimos(app_client) -> None:
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    r = await app_client.get(f"{TIPOS}/catalogo", headers=h)
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert set(cuerpo) == {"bancos", "billeteras", "tipos_de_cuenta", "tipos_de_documento"}
    assert "Bancolombia" in cuerpo["bancos"] and "Nequi" in cuerpo["billeteras"] and "NIT" in cuerpo["tipos_de_documento"]
    colaborador = await _gestor_con_settings(tid, app_client, "colaborador")
    assert (await app_client.get(f"{TIPOS}/catalogo", headers=colaborador)).status_code == 200
    assert (await app_client.get(f"{TIPOS}/catalogo")).status_code in (401, 403)


async def test_document_type_se_guarda_y_vuelve_en_la_config(app_client) -> None:
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    tipo = await _transferencia(app_client, h)
    assert tipo["config"]["documentType"] == "NIT" and tipo["tiene_qr"] is False
    r = await app_client.post(
        TIPOS, headers=h, json={"kind": "transferencia", "nombre": "X", "config": {**CUENTA, "accountNumber": "9", "documentType": "CC\nNIT"}}
    )
    assert r.status_code == 422 and "saltos de línea" in r.text


async def test_subir_ver_y_quitar_el_qr(app_client) -> None:
    tid, slug = await _negocio()
    h = await api_headers(app_client, tid)
    tipo = await _transferencia(app_client, h)

    sin_qr = await app_client.get(f"{TIPOS}/{tipo['id']}/qr", headers=h)
    assert sin_qr.status_code == 404

    r = await _subir(app_client, h, tipo["id"])
    assert r.status_code == 200, r.text
    assert r.json()["tiene_qr"] is True and "qr_key" not in r.json()["config"] and "qr-pago" not in r.text
    assert _en_disco(slug, f"{tipo['id']}.png")
    listado = (await app_client.get(TIPOS, headers=h)).json()["items"]
    assert next(t for t in listado if t["id"] == tipo["id"])["tiene_qr"] is True
    assert "qr-pago" not in (await app_client.get(TIPOS, headers=h)).text

    ver = await app_client.get(f"{TIPOS}/{tipo['id']}/qr", headers=h)
    assert ver.status_code == 200, ver.text
    assert ver.json()["expires_in"] == 15 * 60
    token = ver.json()["url"].split("/api/v1/files/")[1]
    imagen = await app_client.get(f"/api/v1/files/{token}")  # la URL firmada es la autorización: sin cabeceras
    assert imagen.status_code == 200 and imagen.content == PNG

    assert (await app_client.delete(f"{TIPOS}/{tipo['id']}/qr", headers=h)).status_code == 204
    assert not _en_disco(slug, f"{tipo['id']}.png")
    assert (await app_client.get(f"{TIPOS}/{tipo['id']}/qr", headers=h)).status_code == 404
    assert next(t for t in (await app_client.get(TIPOS, headers=h)).json()["items"] if t["id"] == tipo["id"])["tiene_qr"] is False


async def test_reemplazar_el_qr_borra_el_archivo_anterior(app_client) -> None:
    tid, slug = await _negocio()
    h = await api_headers(app_client, tid)
    tipo = await _transferencia(app_client, h)
    assert (await _subir(app_client, h, tipo["id"])).status_code == 200
    assert _en_disco(slug, f"{tipo['id']}.png")
    r = await _subir(app_client, h, tipo["id"], JPEG, "qr.jpg", "image/jpeg")
    assert r.status_code == 200, r.text
    assert _en_disco(slug, f"{tipo['id']}.jpg") and not _en_disco(slug, f"{tipo['id']}.png")
    # Otra del mismo formato pisa el archivo y sigue habiendo uno solo.
    assert (await _subir(app_client, h, tipo["id"], JPEG + b"1", "otro.jpg", "image/jpeg")).status_code == 200
    assert _en_disco(slug, f"{tipo['id']}.jpg")


async def test_imagenes_invalidas_se_rechazan_y_no_dejan_archivo(app_client) -> None:
    tid, slug = await _negocio()
    h = await api_headers(app_client, tid)
    tipo = await _transferencia(app_client, h)
    for contenido, nombre, mime in [
        (GIF, "qr.gif", "image/gif"),
        (b"%PDF-1.7\n", "qr.pdf", "application/pdf"),
        (b"<html></html>", "qr.png", "image/png"),  # dice PNG, no lo es
        (PNG + b"0" * (2 * 1024 * 1024), "grande.png", "image/png"),
        (b"", "vacio.png", "image/png"),
    ]:
        r = await _subir(app_client, h, tipo["id"], contenido, nombre, mime)
        assert r.status_code == 400, (nombre, r.text)
    assert not _en_disco(slug, f"{tipo['id']}.png")
    assert next(t for t in (await app_client.get(TIPOS, headers=h)).json()["items"] if t["id"] == tipo["id"])["tiene_qr"] is False


async def test_solo_propietario_o_master_escriben_el_qr_pero_un_colaborador_lo_ve(app_client) -> None:
    tid, slug = await _negocio()
    master = await api_headers(app_client, tid)
    colaborador = await _gestor_con_settings(tid, app_client, "colaborador")
    dueno = await _gestor_con_settings(tid, app_client, "owner")
    tipo = await _transferencia(app_client, master)

    assert (await _subir(app_client, colaborador, tipo["id"])).status_code == 403
    assert not _en_disco(slug, f"{tipo['id']}.png")
    assert (await _subir(app_client, dueno, tipo["id"])).status_code == 200
    assert (await app_client.delete(f"{TIPOS}/{tipo['id']}/qr", headers=colaborador)).status_code == 403
    assert _en_disco(slug, f"{tipo['id']}.png")  # lo que el colaborador no pudo hacer, no ocurrió
    assert (await app_client.get(f"{TIPOS}/{tipo['id']}/qr", headers=colaborador)).status_code == 200
    assert (await app_client.delete(f"{TIPOS}/{tipo['id']}/qr", headers=dueno)).status_code == 204


async def test_un_negocio_no_ve_ni_toca_el_qr_de_otro(app_client) -> None:
    tid_a, slug_a = await _negocio()
    tid_b, _ = await _negocio()
    ha = await api_headers(app_client, tid_a)
    hb = await api_headers(app_client, tid_b)
    tipo = await _transferencia(app_client, ha)
    assert (await _subir(app_client, ha, tipo["id"])).status_code == 200

    # B usa el id del tipo de A: es 404 en las tres operaciones, y el archivo de A sigue ahí.
    assert (await app_client.get(f"{TIPOS}/{tipo['id']}/qr", headers=hb)).status_code == 404
    assert (await _subir(app_client, hb, tipo["id"], JPEG, "qr.jpg", "image/jpeg")).status_code == 404
    assert (await app_client.delete(f"{TIPOS}/{tipo['id']}/qr", headers=hb)).status_code == 404
    assert _en_disco(slug_a, f"{tipo['id']}.png") and not _en_disco(slug_a, f"{tipo['id']}.jpg")
    assert (await app_client.get(f"{TIPOS}/{tipo['id']}/qr", headers=ha)).status_code == 200


async def test_el_servicio_no_acepta_una_key_de_otro_negocio_ni_con_trucos(app_client) -> None:
    from core.payments import tipos_servicio
    from core.shared.tenant import tenant_scope

    tid, slug = await _negocio()
    h = await api_headers(app_client, tid)
    tipo = await _transferencia(app_client, h)
    async with tenant_scope(tid):
        for key in (f"otro-negocio/qr-pago/{tipo['id']}.png", f"{slug}/qr-pago/../../x.png", f"{slug}/productos/x.png"):
            with pytest.raises(ValueError):
                await tipos_servicio.fijar_qr(uuid.UUID(tipo["id"]), key, slug=slug)


async def test_editar_la_cuenta_conserva_el_qr_y_un_qr_key_del_cliente_se_ignora(app_client) -> None:
    tid, slug = await _negocio()
    h = await api_headers(app_client, tid)
    tipo = await _transferencia(app_client, h)
    assert (await _subir(app_client, h, tipo["id"])).status_code == 200

    r = await app_client.patch(
        f"{TIPOS}/{tipo['id']}", headers=h, json={"config": {**CUENTA, "accountNumber": "999", "qr_key": "../otro/qr-pago/x.png"}}
    )
    assert r.status_code == 200, r.text
    assert r.json()["config"]["accountNumber"] == "999" and r.json()["tiene_qr"] is True
    ver = await app_client.get(f"{TIPOS}/{tipo['id']}/qr", headers=h)  # sigue siendo SU archivo
    assert ver.status_code == 200
    assert _en_disco(slug, f"{tipo['id']}.png")

    # Sin QR, un `qr_key` en el POST o el PATCH no inventa uno.
    otro = await app_client.post(
        TIPOS, headers=h,
        json={"kind": "transferencia", "nombre": "Otra", "config": {**CUENTA, "accountNumber": "7", "qr_key": f"{slug}/qr-pago/{tipo['id']}.png"}},
    )
    assert otro.status_code == 201 and otro.json()["tiene_qr"] is False


async def test_borrar_el_tipo_borra_el_archivo_del_qr(app_client) -> None:
    tid, slug = await _negocio()
    h = await api_headers(app_client, tid)
    tipo = await _transferencia(app_client, h)
    assert (await _subir(app_client, h, tipo["id"])).status_code == 200
    assert (await app_client.delete(f"{TIPOS}/{tipo['id']}", headers=h)).status_code == 204
    assert not _en_disco(slug, f"{tipo['id']}.png")


async def test_el_qr_solo_va_en_cuentas_de_transferencia(app_client) -> None:
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    contra = next(t for t in (await app_client.get(TIPOS, headers=h)).json()["items"] if t["kind"] == "contra_entrega")
    r = await _subir(app_client, h, contra["id"])
    assert r.status_code == 409 and "transferencia" in r.text
    assert (await _subir(app_client, h, str(uuid.uuid4()))).status_code == 404
