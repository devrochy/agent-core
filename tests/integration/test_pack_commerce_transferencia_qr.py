"""`crear_pedido` por transferencia y el QR de la cuenta (ADR-0220, SPEC-59, HU-PAG-09).

- Con QR (y el archivo en la carpeta del negocio) el pedido devuelve `_image_url` firmada de canal (60 min) junto al texto de
  la cuenta, que no cambia.
- Sin QR, sin archivo o en un canal sin imágenes (web) no hay `_image_url`; el pedido NO falla y el texto de la cuenta llega
  (en web con una línea que ofrece el QR por WhatsApp).
- El QR no entra al resultado que ve el modelo.
"""

from __future__ import annotations

import os
import uuid

import pytest
from conftest import TEST_ALPHA_ID

pytestmark = [
    pytest.mark.usefixtures("tenant_setup"),  # crea el negocio de prueba (con su slug) si falta
    pytest.mark.aislamiento,  # el QR sale de la carpeta del negocio del turno
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

T1 = TEST_ALPHA_ID
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64
DATOS = {
    "full_name": "Test Cliente", "id_document": "123", "address": "Calle 1", "municipality": "Manizales", "city": "Manizales",
}


def _contexto(canal: str):
    from core.mcp.types import ToolContext

    return ToolContext(
        conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), idempotency_key=f"test:{uuid.uuid4().hex[:8]}", channel=canal
    )


async def _cuenta(*, con_qr: bool, archivo: bool = True) -> uuid.UUID:
    """Una transferencia del negocio de prueba (única entre corridas) y, si se pide, su QR."""
    from core import almacenamiento
    from core.payments import tipos_servicio
    from core.shared.tenant import tenant_slug

    for t in await tipos_servicio.listar():  # solo la cuenta de este test ofrece QR
        if t.kind == "transferencia" and t.enabled:
            await tipos_servicio.actualizar(t.id, enabled=False)
    numero = uuid.uuid4().hex[:10]
    tipo = await tipos_servicio.crear(
        "transferencia", "Cuenta QR", {"entity": "Nequi", "accountNumber": numero, "holderName": "Ana", "holderDocument": "55", "documentType": "NIT"}
    )
    if con_qr:
        slug = await tenant_slug(T1)
        key = f"{slug}/qr-pago/{tipo.id}.png"
        if archivo:
            almacenamiento.guardar("qr_pago", PNG, mimetype="image/png", tenant_slug=slug, nombre_base=str(tipo.id))
        await tipos_servicio.fijar_qr(tipo.id, key, slug=slug)
    return tipo.id


async def _pedir(canal: str) -> dict:
    from pack_commerce.models import Quote, QuoteItem
    from pack_commerce.skills import OrderSkill

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    contexto = _contexto(canal)
    async with tenant_scope(T1):
        async with get_session() as session:
            quote = Quote(
                tenant_id=T1, conversation_id=uuid.uuid4(), customer_id=contexto.customer_id,
                subtotal=60_000.0, discount=0, total=60_000.0, status="aceptada",
            )
            session.add(quote)
            await session.flush()
            session.add(QuoteItem(tenant_id=T1, quote_id=quote.id, variant_id=uuid.uuid4(), quantity=1, unit_price=60_000.0))
            quote_id = str(quote.id)
        return await OrderSkill().crear_pedido(
            {"quote_id": quote_id, "payment_method": "transferencia", "delivery_method": "domicilio", "customer_data": DATOS}, contexto
        )


async def test_con_qr_el_pedido_trae_la_imagen_firmada_y_el_texto_de_la_cuenta() -> None:
    from core.shared.tenant import tenant_scope

    async with tenant_scope(T1):
        await _cuenta(con_qr=True)
        r = await _pedir("whatsapp")
    assert "error" not in r, r
    assert r["_image_url"].split("/api/v1/files/")[1]  # URL firmada del controlador de archivos
    assert "Nequi" in r["_safe_append"] and "N° " in r["_safe_append"]
    assert "a nombre de Ana NIT 55" in r["_safe_append"]  # el tipo de documento acompaña al titular
    assert "QR" not in r["_safe_append"]  # el QR acompaña: aquí lo lleva la imagen


async def test_la_url_del_qr_vive_lo_que_un_canal_necesita() -> None:
    from core import almacenamiento
    from core.almacenamiento import firmas
    from core.shared.tenant import tenant_scope

    async with tenant_scope(T1):
        await _cuenta(con_qr=True)
        r = await _pedir("whatsapp")
    token = r["_image_url"].split("/api/v1/files/")[1]
    assert firmas.verificar(token) is not None
    assert almacenamiento.URL_TTL_CANAL == 60 * 60
    vencido = almacenamiento.url(firmas.verificar(token), -1).split("/api/v1/files/")[1]
    assert firmas.verificar(vencido) is None


async def test_sin_qr_no_hay_imagen() -> None:
    from core.shared.tenant import tenant_scope

    async with tenant_scope(T1):
        await _cuenta(con_qr=False)
        r = await _pedir("whatsapp")
    assert "error" not in r, r
    assert "_image_url" not in r and "Nequi" in r["_safe_append"] and "QR" not in r["_safe_append"]


async def test_con_la_key_pero_sin_archivo_se_omite_sin_romper() -> None:
    from core.shared.tenant import tenant_scope

    async with tenant_scope(T1):
        await _cuenta(con_qr=True, archivo=False)
        r = await _pedir("whatsapp")
    assert "error" not in r, r
    assert "_image_url" not in r and "Nequi" in r["_safe_append"]


async def test_en_el_chat_web_no_se_adjunta_imagen_y_el_texto_ofrece_el_qr_por_whatsapp() -> None:
    from core.shared.tenant import tenant_scope

    async with tenant_scope(T1):
        await _cuenta(con_qr=True)
        r = await _pedir("web")
    assert "error" not in r, r
    assert "_image_url" not in r  # `send_image` del chat web lanza NotImplementedError: la burbuja con la cuenta no llegaría
    assert "Nequi" in r["_safe_append"] and r["_safe_append"].endswith("pídelo por WhatsApp.")


async def test_el_modelo_no_ve_el_qr() -> None:
    from core.orchestrator.safe_renderer import strip_reserved_keys
    from core.shared.tenant import tenant_scope

    async with tenant_scope(T1):
        await _cuenta(con_qr=True)
        r = await _pedir("whatsapp")
    visto = str(strip_reserved_keys(r))
    assert "qr-pago" not in visto and "files/" not in visto and "Nequi" not in visto
