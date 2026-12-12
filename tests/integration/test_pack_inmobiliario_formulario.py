"""Formulario público de captación (HU-INMO-18) contra el stack real (Postgres + Redis, RLS forzada).

`POST /api/pack/pack_inmobiliario/captaciones/{slug}`: negocio solo desde el slug, pack y formulario habilitados, Turnstile
obligatorio y fail-closed (hostname y acción), cliente web aparte del de WhatsApp, autorización registrada en el core y
nada que devuelva datos existentes. Turnstile se sustituye por un doble que registra con qué lo llamó la ruta (la red real
de Cloudflare no se toca; su lógica la cubre `tests/test_security_turnstile.py`)."""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from _api_helpers import ADMIN_EMAIL, uniq
from sqlalchemy import select

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7\x9a\xa0\xa0\x00\x00\x00\x00IEND\xaeB`\x82"
)
HOST = "propiedades.example.com"
SECRETO = "ts-secreto-inmo"


async def _negocio(*, pack: bool = True, formulario: bool = True, turnstile_secret: str = SECRETO, origenes: list[str] | None = None) -> tuple[uuid.UUID, str]:
    from _habilidades import onboard_tenant

    from core.db.session import get_session
    from core.leads import config as config_leads
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    slug = uniq("inmo18f")
    tid, _ = await onboard_tenant(
        name=f"Inmobiliaria {slug}",
        slug=slug,
        business_description="Test del formulario de captación.",
        persona={"tone": "cercano"},
        admin_email=ADMIN_EMAIL,
        packs=["pack_inmobiliario"] if pack else None,
    )
    async with tenant_scope(tid):
        await plugin_manager.save_config(
            "pack_inmobiliario",
            {"formulario_activo": formulario, "formulario_origenes": [f"https://{HOST}"] if origenes is None else origenes},
        )
        async with get_session() as session:
            await config_leads.guardar(session, tid, config_leads.ConfigCaptarLeads(lead_intake_turnstile=turnstile_secret))
    return tid, slug


@pytest.fixture
def turnstile_doble(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Reemplaza `core.security.turnstile.verificar`: devuelve `resultado` y deja las llamadas para revisarlas."""
    from core.security import turnstile

    estado: dict[str, Any] = {"resultado": True, "llamadas": []}

    async def verificar(token: str, secret: str, ip: str | None, **kw: Any) -> bool:
        estado["llamadas"].append({"token": token, "secret": secret, **kw})
        return bool(estado["resultado"]) and bool(token)

    monkeypatch.setattr(turnstile, "verificar", verificar)
    return estado


def _campos(**extra: str) -> dict[str, str]:
    return {
        "nombre": "Rosa Propietaria",
        "telefono": "+573001112233",
        "operacion": "arriendo",
        "tipo": "apartamento",
        "canon_mensual": "1800000",
        "area_privada_m2": "60",
        "habitaciones": "3",
        "lat": "5.0700",
        "lng": "-75.5200",
        "autorizacion": "true",
        "turnstile_token": "tok-ok",
        **extra,
    }


def _fotos(n: int = 3) -> list[tuple[str, tuple[str, bytes, str]]]:
    return [("fotos", (f"f{i}.png", PNG, "image/png")) for i in range(n)]


async def _enviar(client, slug: str, campos: dict[str, str] | None = None, fotos: Any = None):
    return await client.post(
        f"/api/pack/pack_inmobiliario/captaciones/{slug}", data=_campos() if campos is None else campos, files=_fotos() if fotos is None else fotos
    )


async def _captaciones(tid: uuid.UUID) -> list[Any]:
    from pack_inmobiliario.models import Captacion

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            return list((await s.execute(select(Captacion).where(Captacion.tenant_id == tid))).scalars())


async def _clientes_y_consentimientos(tid: uuid.UUID) -> tuple[list[Any], list[Any]]:
    from core.db.models import Customer, CustomerConsent
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            return (
                list((await s.execute(select(Customer).where(Customer.tenant_id == tid))).scalars()),
                list((await s.execute(select(CustomerConsent).where(CustomerConsent.tenant_id == tid))).scalars()),
            )


async def test_una_captacion_valida_crea_propietario_web_autorizacion_y_captacion(app_client, turnstile_doble) -> None:
    tid, slug = await _negocio()
    r = await _enviar(app_client, slug)
    assert r.status_code == 200 and r.json() == {"ok": True}

    [cap] = await _captaciones(tid)
    assert cap.canal == "formulario" and cap.estado == "enviada" and len(cap.fotos) == 3
    assert cap.datos["tipo"] == "apartamento" and cap.datos["canon_mensual"] == 1800000 and cap.datos["lat"] == 5.07
    assert all(k.startswith(f"{slug}/captaciones/{cap.id}/") for k in cap.fotos)
    assert cap.validaciones["duplicado_de"] == []

    clientes, consentimientos = await _clientes_y_consentimientos(tid)
    propietario = next(c for c in clientes if c.id == cap.propietario_customer_id)
    assert propietario.channel == "web" and propietario.external_id == "+573001112233"
    [consentimiento] = [c for c in consentimientos if c.customer_id == propietario.id]
    assert (consentimiento.proposito, consentimiento.estado, consentimiento.origen) == ("tratamiento_datos", "otorgado", "formulario")
    assert consentimiento.version_aviso and consentimiento.evidencia == f"captacion:{cap.id}"

    # Turnstile se pidió con el secreto del negocio, el host de `formulario_origenes` y la acción de la captación.
    [llamada] = turnstile_doble["llamadas"]
    assert llamada["secret"] == SECRETO and llamada["hostnames"] == [HOST] and llamada["action"] == "captacion_inmueble"


async def test_sin_autorizacion_no_se_crea_nada_y_no_se_gasta_el_token(app_client, turnstile_doble) -> None:
    tid, slug = await _negocio()
    for valor in ("", "false", "no"):
        r = await _enviar(app_client, slug, _campos(autorizacion=valor))
        assert r.status_code == 422 and r.json() == {"error": "autorizacion_requerida"}
    assert await _captaciones(tid) == [] and turnstile_doble["llamadas"] == []
    assert not [c for c in (await _clientes_y_consentimientos(tid))[0] if c.channel == "web"]


async def test_turnstile_fallido_o_ausente_no_crea_nada(app_client, turnstile_doble) -> None:
    tid, slug = await _negocio()
    turnstile_doble["resultado"] = False
    r = await _enviar(app_client, slug)
    assert r.status_code == 403 and r.json() == {"error": "turnstile_failed"}
    turnstile_doble["resultado"] = True
    sin_token = _campos()
    del sin_token["turnstile_token"]
    assert (await _enviar(app_client, slug, sin_token)).status_code == 403
    assert await _captaciones(tid) == []


async def test_sin_turnstile_u_origenes_la_ruta_no_abre(app_client, turnstile_doble) -> None:
    _, sin_secreto = await _negocio(turnstile_secret="")
    _, sin_origenes = await _negocio(origenes=[])
    for slug in (sin_secreto, sin_origenes):
        r = await _enviar(app_client, slug)
        assert r.status_code == 404 and r.json() == {"error": "tenant_unknown"}  # no se revela que el negocio tiene el pack
    assert turnstile_doble["llamadas"] == []


async def test_formulario_apagado_y_negocio_inexistente(app_client, turnstile_doble) -> None:
    tid, apagado = await _negocio(formulario=False)
    assert (await _enviar(app_client, apagado)).json() == {"error": "tenant_unknown"}
    assert (await _enviar(app_client, "negocio-que-no-existe")).json() == {"error": "tenant_unknown"}
    assert await _captaciones(tid) == []


async def test_un_negocio_sin_el_pack_responde_como_si_no_existiera(app_client, turnstile_doble) -> None:
    tid, slug = await _negocio(pack=False)
    r = await _enviar(app_client, slug)
    assert r.status_code == 404 and r.json() == {"error": "tenant_unknown"}
    assert await _captaciones(tid) == [] and turnstile_doble["llamadas"] == []


async def test_datos_incompletos_o_invalidos_se_rechazan(app_client, turnstile_doble) -> None:
    tid, slug = await _negocio()
    sin_precio = _campos()
    del sin_precio["canon_mensual"]
    casos = [
        (sin_precio, _fotos()),
        (_campos(lat="95"), _fotos()),
        (_campos(tipo="castillo"), _fotos()),
        (_campos(), _fotos(1)),  # menos de `fotos_minimas`
        (_campos(telefono="web:abc"), _fotos()),  # el espacio de ids del chat web no se toca
        (_campos(nombre=""), _fotos()),
    ]
    for campos, fotos in casos:
        r = await _enviar(app_client, slug, campos, fotos)
        assert r.status_code == 422, campos
    assert await _captaciones(tid) == []


async def test_una_foto_que_no_es_imagen_se_rechaza_y_no_deja_archivos(app_client, turnstile_doble) -> None:
    tid, slug = await _negocio()
    r = await _enviar(app_client, slug, _campos(), [("fotos", ("a.txt", b"no soy una imagen", "text/plain"))] * 3)
    assert r.status_code == 422 and r.json() == {"error": "foto_invalida"}
    assert await _captaciones(tid) == []


async def test_el_cupo_por_slug_e_ip_corta_los_envios_en_rafaga(app_client, turnstile_doble) -> None:
    _, slug = await _negocio()
    codigos = [(await _enviar(app_client, slug, _campos(autorizacion="no"))).status_code for _ in range(8)]
    assert codigos[:6] == [422] * 6 and codigos[6:] == [429, 429]


async def test_reenviar_lo_mismo_no_duplica_y_responde_igual(app_client, turnstile_doble) -> None:
    tid, slug = await _negocio()
    assert (await _enviar(app_client, slug)).json() == {"ok": True}
    assert (await _enviar(app_client, slug)).json() == {"ok": True}
    assert len(await _captaciones(tid)) == 1


async def test_el_tenant_sale_solo_del_slug_y_el_cliente_de_whatsapp_no_se_toca(app_client, turnstile_doble) -> None:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, slug = await _negocio()
    otro, _ = await _negocio()
    async with tenant_scope(tid):
        async with get_session() as s:
            wa = Customer(tenant_id=tid, channel="whatsapp", external_id="573001112233", contact_phone="+573001112233", name="Rosa WA")
            s.add(wa)
            await s.flush()
            wa_id = wa.id
    r = await _enviar(app_client, slug, _campos(tenant_id=str(otro), slug="otro"))
    assert r.json() == {"ok": True}
    assert len(await _captaciones(tid)) == 1 and await _captaciones(otro) == []
    clientes, consentimientos = await _clientes_y_consentimientos(tid)
    assert {c.channel for c in clientes if c.id != wa_id and c.external_id == "+573001112233"} == {"web"}
    assert not [c for c in consentimientos if c.customer_id == wa_id]  # el de WhatsApp no hereda la autorización
    assert (await _clientes_y_consentimientos(otro))[1] == []


async def test_un_inmueble_del_mismo_tipo_a_30_m_marca_posible_duplicado(app_client, turnstile_doble) -> None:
    from pack_inmobiliario import inventario

    from core.shared.tenant import tenant_scope

    tid, slug = await _negocio()
    async with tenant_scope(tid):
        await inventario.crear_inmueble(
            {"codigo": "EX-1", "operacion": "arriendo", "tipo": "apartamento", "canon_mensual": 1500000, "lat": 5.07005, "lng": -75.52005}
        )
        await inventario.crear_inmueble(
            {"codigo": "EX-2", "operacion": "arriendo", "tipo": "casa", "canon_mensual": 1500000, "lat": 5.07005, "lng": -75.52005}
        )
    assert (await _enviar(app_client, slug)).json() == {"ok": True}
    [cap] = await _captaciones(tid)
    assert [d["codigo"] for d in cap.validaciones["duplicado_de"]] == ["EX-1"]  # la casa (otro tipo) no cuenta


async def test_un_cliente_web_que_ya_existe_no_se_modifica_ni_se_le_pisa_una_revocacion(app_client, turnstile_doble) -> None:
    from core import consentimiento
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, slug = await _negocio()
    async with tenant_scope(tid):
        async with get_session() as s:
            previo = Customer(tenant_id=tid, channel="web", external_id="+573001112233", name=None)
            s.add(previo)
            await s.flush()
            previo_id = previo.id
            await consentimiento.registrar(
                s, tenant_id=tid, customer_id=previo_id, estado=consentimiento.REVOCADO, version="v1", origen="aviso_en_chat"
            )
    # Quien conoce el teléfono no puede revivir la autorización ni escribir sobre el cliente: respuesta idéntica, nada creado.
    assert (await _enviar(app_client, slug)).json() == {"ok": True}
    assert await _captaciones(tid) == []
    clientes, consentimientos = await _clientes_y_consentimientos(tid)
    assert next(c for c in clientes if c.id == previo_id).name is None
    assert [c.estado for c in consentimientos if c.customer_id == previo_id] == ["revocado"]


async def test_sin_content_length_no_se_lee_el_cuerpo(app_client, turnstile_doble) -> None:
    _, slug = await _negocio()

    async def cuerpo():
        yield b"--x\r\n"

    r = await app_client.post(
        f"/api/pack/pack_inmobiliario/captaciones/{slug}",
        content=cuerpo(),
        headers={"content-type": "multipart/form-data; boundary=x", "transfer-encoding": "chunked"},
    )
    assert r.status_code == 411
