"""Una URL firmada solo sale para un archivo de la carpeta que corresponde (ADR-0085 enmendado).

La firma es la única autorización de `GET /api/v1/files/{token}`, así que quien firma comprueba antes de quién es la key.
Los valores se siembran directo en la base cuando se prueba la lectura: la validación al escribir es otra barrera y tiene
su propia prueba.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import select, text

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

LEADS = "/api/v1/admin/leads"
INMO = "/api/v1/pack/inmobiliario"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


async def _negocio(*packs: str) -> tuple[uuid.UUID, str]:
    from _habilidades import onboard_tenant

    slug = uniq("firma")
    tid, _ = await onboard_tenant(
        name=slug, slug=slug, persona={"tone": "cercano"}, admin_email="admin@local",
        packs=list(packs), sembrar_ejemplos=False,
    )
    return tid, slug


async def _cliente(tid: uuid.UUID, **perfil: Any) -> uuid.UUID:
    """Cliente con ese perfil guardado tal cual, sin pasar por la API."""
    from core.db.models import Customer
    from core.db.session import get_session
    from core.memory import facts
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        cliente = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uniq('n')}", name="Ana")
        session.add(cliente)
        await session.flush()
        if perfil:
            await facts.escribir_hechos(
                session, tenant_id=tid, customer_id=cliente.id, namespace=facts.PERFIL, valores=perfil, source="import"
            )
        return cliente.id


async def _perfil_guardado(tid: uuid.UUID, cliente: uuid.UUID) -> dict[str, Any]:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        fila = await session.get(Customer, cliente)
        assert fila is not None
        return dict(fila.attributes or {})


def _archivo(key: str, contenido: bytes = PNG) -> str:
    from core.onboarding import tenants_root

    ruta = tenants_root() / key
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_bytes(contenido)
    return key


async def _sql(tid: uuid.UUID, sentencia: str, **params: Any) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        await session.execute(text(sentencia), params)


async def _descarga(app_client, url: str):
    return await app_client.get("/api/v1/files/" + url.rsplit("/", 1)[1])


# ------------------------------------------------------------------ foto del cliente: lectura
@pytest.mark.parametrize("clave", ["avatar_url", "foto", "avatar"])
async def test_la_foto_del_cliente_no_firma_un_archivo_de_otro_negocio(app_client, clave: str) -> None:
    tid, _ = await _negocio()
    _, otro = await _negocio()
    for carpeta in ("docs", "avatares-clientes"):
        ajeno = _archivo(f"{otro}/{carpeta}/README.md", b"privado")
        cliente = await _cliente(tid, **{clave: ajeno})
        headers = await api_headers(app_client, tid)

        ficha = (await app_client.get(f"{LEADS}/{cliente}", headers=headers)).json()
        assert ficha["perfil"]["avatar_url"] is None
        lista = (await app_client.get(LEADS, headers=headers)).json()["items"]
        assert next(i for i in lista if i["id"] == str(cliente))["perfil"]["avatar_url"] is None


async def test_la_foto_del_cliente_solo_sale_de_su_carpeta(app_client) -> None:
    tid, slug = await _negocio()
    _, otro = await _negocio()
    _archivo(f"{otro}/avatares-clientes/a.png")
    headers = await api_headers(app_client, tid)
    malos: list[Any] = [
        _archivo(f"{slug}/facturas/f.pdf"),
        _archivo(f"avatares/{uuid.uuid4()}.png"),
        f"{slug}/avatares-clientes/no-existe.png",
        f"{slug}/avatares-clientes/../../{otro}/avatares-clientes/a.png",
        f"{slug}/avatares-clientes/{'a' * 400}.png",
        7,
        True,
    ]
    clientes = [await _cliente(tid, avatar_url=malo) for malo in malos]

    lista = await app_client.get(LEADS, headers=headers)
    assert lista.status_code == 200, lista.text
    assert {i["id"] for i in lista.json()["items"]} == {str(c) for c in clientes}
    assert [i["perfil"]["avatar_url"] for i in lista.json()["items"]] == [None] * len(malos)
    assert (await app_client.get(f"{LEADS}/export.csv", headers=headers)).status_code == 200


async def test_la_foto_subida_y_la_externa_se_siguen_viendo(app_client) -> None:
    tid, slug = await _negocio()
    headers = await api_headers(app_client, tid)
    cliente = await _cliente(tid)
    r = await app_client.post(
        f"{LEADS}/{cliente}/avatar", headers=headers, files={"file": ("foto.png", PNG, "image/png")}
    )
    assert r.status_code == 200, r.text
    descarga = await _descarga(app_client, r.json()["perfil"]["avatar_url"])
    assert descarga.status_code == 200 and descarga.content == PNG
    assert (await _perfil_guardado(tid, cliente))["avatar_url"] == f"{slug}/avatares-clientes/{cliente}.png"

    externa = await _cliente(tid, avatar_url="https://cdn.ejemplo.com/a.png")
    ficha = (await app_client.get(f"{LEADS}/{externa}", headers=headers)).json()
    assert ficha["perfil"]["avatar_url"] == "https://cdn.ejemplo.com/a.png"


# ------------------------------------------------------------------ foto del cliente: escritura
@pytest.mark.parametrize("clave", ["avatar_url", "foto", "avatar", "foto_perfil", "Avatar URL"])
async def test_la_ficha_solo_acepta_una_foto_https(app_client, clave: str) -> None:
    tid, slug = await _negocio()
    headers = await api_headers(app_client, tid)
    cliente = await _cliente(tid)
    for malo in ("otro/docs/README.md", f"{slug}/facturas/f.pdf", "http://cdn.ejemplo.com/a.png", "https://", 7):
        r = await app_client.patch(f"{LEADS}/{cliente}", headers=headers, json={"datos": {clave: malo}})
        assert r.status_code == 400, f"{malo}: {r.text}"
        assert clave in r.json()["error"]["fields"]
    assert await _perfil_guardado(tid, cliente) == {}

    r = await app_client.patch(
        f"{LEADS}/{cliente}", headers=headers, json={"datos": {clave: "https://cdn.ejemplo.com/a.png"}}
    )
    assert r.status_code == 200 and r.json()["perfil"]["avatar_url"] == "https://cdn.ejemplo.com/a.png"
    r = await app_client.patch(f"{LEADS}/{cliente}", headers=headers, json={"datos": {clave: ""}})
    assert r.status_code == 200 and r.json()["perfil"]["avatar_url"] is None


async def test_los_datos_base_tampoco_aceptan_un_archivo_como_foto(app_client) -> None:
    tid, _ = await _negocio()
    headers = await api_headers(app_client, tid)
    cliente = await _cliente(tid)
    for cuerpo in ({"valores": {"avatar_url": "otro/docs/README.md"}}, {"otros": {"foto": "otro/docs/README.md"}}):
        r = await app_client.patch(f"{LEADS}/{cliente}/perfil", headers=headers, json=cuerpo)
        assert r.status_code == 400, r.text
    assert await _perfil_guardado(tid, cliente) == {}


async def test_cambiar_o_quitar_la_foto_no_toca_un_valor_previo_ajeno(app_client) -> None:
    from core.almacenamiento import abrir

    tid, _ = await _negocio()
    _, otro = await _negocio()
    headers = await api_headers(app_client, tid)
    ajeno = _archivo(f"{otro}/avatares-clientes/a.png")
    for previo in (ajeno, 7, {"a": 1}, "a" * 400):
        cliente = await _cliente(tid, avatar_url=previo)
        assert (await app_client.delete(f"{LEADS}/{cliente}/avatar", headers=headers)).status_code == 204
        cliente = await _cliente(tid, avatar_url=previo)
        r = await app_client.post(
            f"{LEADS}/{cliente}/avatar", headers=headers, files={"file": ("foto.png", PNG, "image/png")}
        )
        assert r.status_code == 200 and r.json()["perfil"]["avatar_url"], r.text
    assert abrir(ajeno) is not None


@pytest.mark.parametrize("clave", ["avatar_url", "foto", "avatar"])
async def test_el_agente_solo_guarda_una_foto_https(clave: str) -> None:
    from core.composicion.core_skill import CoreSkill
    from core.mcp.types import ToolContext
    from core.shared.tenant import tenant_scope

    tid, _ = await _negocio()
    cliente = await _cliente(tid)
    ctx = ToolContext(
        customer_id=cliente, conversation_id=uuid.uuid4(), idempotency_key=uuid.uuid4().hex, channel="whatsapp"
    )
    async with tenant_scope(tid):
        for malo in ("otro/docs/README.md", {"a": 1}, ["x"]):
            assert "error" in await CoreSkill()._update_customer_profile({"attributes": {clave: malo}}, ctx)
        assert await _perfil_guardado(tid, cliente) == {}
        bien = await CoreSkill()._update_customer_profile({"attributes": {clave: "https://cdn.ejemplo.com/a.png"}}, ctx)
    assert bien["status"] == "ok"


# ------------------------------------------------------------------ foto del usuario del panel
async def test_la_foto_del_usuario_solo_sale_de_su_carpeta(app_client) -> None:
    from core.admin.auth import hash_password
    from core.db.models import Admin, TenantUser
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, slug = await _negocio()
    ajeno = _archivo(f"{slug}/docs/README.md", b"privado")
    email = f"{uniq('foto')}@p0.test"
    async with tenant_scope(tid), get_session() as session:
        admin = Admin(email=email, password_hash=hash_password("clave-segura-123"), role="owner", avatar_url=ajeno)
        session.add(admin)
        await session.flush()
        session.add(TenantUser(tenant_id=tid, admin_id=admin.id, role="owner"))
        admin_id = admin.id
    propio = await api_headers(app_client, tid, email=email, password="clave-segura-123")

    assert (await app_client.get("/api/v1/admin/me", headers=propio)).json()["avatar_url"] is None
    assert (await app_client.get("/api/v1/admin/me/avatar", headers=propio)).status_code == 404
    equipo = (await app_client.get("/api/v1/admin/collaborators", headers=propio)).json()
    equipo = equipo["items"] if isinstance(equipo, dict) else equipo
    assert next(c for c in equipo if c["id"] == str(admin_id))["avatar_url"] is None
    assert (await app_client.get(f"/api/v1/admin/collaborators/{admin_id}/avatar", headers=propio)).status_code == 404

    # Quitar la foto tampoco borra un archivo de otra carpeta.
    from core.almacenamiento import abrir

    assert (await app_client.delete("/api/v1/admin/me/avatar", headers=propio)).status_code == 204
    assert abrir(ajeno) is not None


# ------------------------------------------------------------------ inmuebles y captaciones
async def test_las_fotos_de_inmuebles_solo_salen_de_la_carpeta_del_inmueble(app_client) -> None:
    from pack_inmobiliario import captaciones, ficha
    from pack_inmobiliario.models import Captacion, Inmueble, Medio

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, slug = await _negocio("pack_inmobiliario")
    _, otro = await _negocio()
    headers = await api_headers(app_client, tid)
    async with tenant_scope(tid), get_session() as session:
        inmueble = Inmueble(codigo=uniq("I"), titulo="Casa", operacion="venta", tipo="casa", precio_venta=1000000, estado_comercial="publicado")
        session.add(inmueble)
        await session.flush()
        iid = inmueble.id
        ajena = _archivo(f"{otro}/inmuebles/{iid}/a.png")
        propia = _archivo(f"{slug}/inmuebles/{iid}/b.png")
        session.add(Medio(inmueble_id=iid, tipo="foto", storage_key=ajena, orden=0, es_portada=True))
        await session.flush()

    async with tenant_scope(tid):
        datos = await ficha.cargar(iid)
        assert datos is not None and ficha.url_portada(datos) is None
    detalle = (await app_client.get(f"{INMO}/inmuebles/{iid}", headers=headers)).json()
    assert detalle["fotos"] == [] and detalle["portada_url"] is None
    lista = (await app_client.get(f"{INMO}/inmuebles", headers=headers)).json()["items"]
    assert lista[0]["portada_url"] is None

    async with tenant_scope(tid), get_session() as session:
        session.add(Medio(inmueble_id=iid, tipo="foto", storage_key=propia, orden=1))
    async with tenant_scope(tid):  # la portada marcada no sirve: el chat usa la siguiente, como el panel
        datos = await ficha.cargar(iid)
        assert datos is not None and datos.portada_key == propia
    detalle = (await app_client.get(f"{INMO}/inmuebles/{iid}", headers=headers)).json()
    assert len(detalle["fotos"]) == 1
    assert (await _descarga(app_client, detalle["portada_url"])).status_code == 200
    lista = (await app_client.get(f"{INMO}/inmuebles", headers=headers)).json()["items"]
    assert (await _descarga(app_client, lista[0]["portada_url"])).status_code == 200

    async with tenant_scope(tid):
        cid = await captaciones.crear_captacion({"operacion": "venta", "tipo": "casa"})
        async with get_session() as session:
            captacion = (await session.execute(select(Captacion).where(Captacion.id == cid))).scalar_one_or_none()
            assert captacion is not None
            captacion.fotos = [
                _archivo(f"{otro}/captaciones/{cid}/a.png"),
                _archivo(f"{slug}/captaciones/{cid}/b.png"),
            ]
    fotos = (await app_client.get(f"{INMO}/captaciones/{cid}", headers=headers)).json()["fotos"]
    assert len(fotos) == 1
    assert (await _descarga(app_client, fotos[0])).status_code == 200


# ------------------------------------------------------------------ evidencia de los reportes
async def test_la_evidencia_de_un_reporte_solo_sale_de_su_carpeta() -> None:
    from core.api.routers import platform_feedback
    from core.db.models import Admin
    from core.db.session import get_session

    tid, slug = await _negocio()
    _, otro = await _negocio()
    async with get_session() as session:
        autor = Admin(email=f"{uniq('fb')}@p0.test", password_hash="x", role="owner")
        session.add(autor)
        await session.flush()
        autor_id = autor.id
    rid = uuid.uuid4()
    await _sql(
        tid,
        "insert into feedback_reports (id, tenant_id, autor_admin_id, tipo, area, titulo, descripcion, idempotency_key)"
        " values (:id, :t, :a, 'mejora', 'otra', 'Un título', 'Una descripción larga', :k)",
        id=rid, t=tid, a=autor_id, k=uuid.uuid4().hex,
    )
    for orden, dueño in enumerate((otro, slug)):
        await _sql(
            tid,
            "insert into feedback_attachments (tenant_id, report_id, orden, storage_key, mimetype, bytes, sha256)"
            " values (:t, :r, :o, :k, 'image/png', 10, :s)",
            t=tid, r=rid, o=orden, k=f"{dueño}/feedback/{rid}/z.png", s=str(orden) * 64,
        )
    detalle = await platform_feedback._detalle(rid)
    assert [a.orden for a in detalle.adjuntos] == [1]
