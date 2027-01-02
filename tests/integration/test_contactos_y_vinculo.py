"""HU-PERS-03 · Alta de contactos autorizados (API) y vínculo por código (Telegram y QR), ADR-0228 §6 y su adenda.

- **API:** agregar y quitar números (Meta y Twilio), sin duplicados vivos, cada cambio en `audit_log`; en QR y Telegram
  el alta es por código; el código solo se genera en una conexión restringida.
- **Vínculo:** el código es de un solo uso y vence; quien lo envía queda autorizado con el id EXACTO del canal; no se
  crea cliente, conversación, mensaje ni cuota; un código malo se trata como un rechazo normal (silencio).
- **Aislamiento:** un código vale en su conexión y su negocio, y en ningún otro.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from _api_helpers import api_headers, uniq
from test_acceso_restringido import _acceso, _campos, _clientes, _cuenta, _entrar, _rechazos
from test_kernel_ingress import _filas, _inmediato, _negocio, _sin_llm
from test_pausa_conexion_propia import _conexion

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

_API = "/api/v1/admin/connections"


async def _telegram(tid: uuid.UUID) -> tuple[uuid.UUID, str]:
    from core.db.models import ChannelConnection
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    ext = uniq("tg")
    async with tenant_scope(tid):
        async with get_session() as session:
            fila = ChannelConnection(
                tenant_id=tid,
                channel="telegram",
                provider="telegram",
                type_id="telegram",
                category="communication",
                label="Telegram",
                active=True,
                is_primary=False,
                external_id=ext,
            )
            session.add(fila)
            await session.flush()
            cid = fila.id
    from release_de_prueba import release_inicial

    await release_inicial(tid)
    return cid, ext


async def _twilio(tid: uuid.UUID) -> uuid.UUID:
    from core.db.models import ChannelConnection
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            fila = ChannelConnection(
                tenant_id=tid,
                channel="whatsapp",
                provider="twilio",
                type_id="whatsapp_twilio",
                category="communication",
                label="Twilio",
                active=True,
                is_primary=False,
                external_id=uniq("tw"),
            )
            session.add(fila)
            await session.flush()
            return fila.id


async def _codigo(app_client, h, cid: uuid.UUID) -> str:
    r = await app_client.post(f"{_API}/{cid}/access/link-code", headers=h)
    assert r.status_code == 200, r.text
    return r.json()["codigo"]


def _tg(tid, cid, ext, remitente: str, texto: str, **extra: str) -> dict[str, str]:
    return _campos(
        tid, cid, ext, remitente, provider="telegram", channel="telegram", content=texto, **extra
    )


async def _contactos(tid: uuid.UUID, cid: uuid.UUID) -> list[dict[str, Any]]:
    return await _filas(
        tid,
        "SELECT canal, external_id, creado_por, deleted_at FROM connection_authorized_contacts "
        "WHERE tenant_id = :t AND connection_id = :c ORDER BY created_at",
        t=tid,
        c=cid,
    )


async def _auditoria(tid: uuid.UUID, accion: str) -> list[dict[str, Any]]:
    return await _filas(
        tid,
        "SELECT actor, input FROM audit_log WHERE tenant_id = :t AND action = :a",
        t=tid,
        a=accion,
    )


# ================================================================ API: alta por número
async def test_agregar_un_numero_lo_normaliza_lo_autoriza_y_queda_auditado(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "manual")  # WhatsApp Meta
    h = await api_headers(app_client, tid)

    r = await app_client.post(
        f"{_API}/{cid}/access/contacts",
        headers=h,
        json={"numero": "+57 300 123 4567", "etiqueta": "Yo"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["external_id"] == "whatsapp:+573001234567" and r.json()["canal"] == "whatsapp"
    [fila] = await _contactos(tid, cid)
    assert fila["external_id"] == "whatsapp:+573001234567" and fila["creado_por"] is not None
    [a] = await _auditoria(tid, "connection.contact_added")
    assert a["input"]["connection_id"] == str(cid) and a["actor"].startswith("admin:")


async def test_un_numero_corto_dice_como_escribirlo(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "manual")
    h = await api_headers(app_client, tid)
    for numero in ("300", ""):
        r = await app_client.post(f"{_API}/{cid}/access/contacts", headers=h, json={"numero": numero})
        assert r.status_code == 422 and r.json()["error"]["code"] == "numero_invalido", r.text


async def test_el_mismo_numero_dos_veces_se_rechaza_sin_segunda_fila_viva(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "manual")
    h = await api_headers(app_client, tid)
    cuerpo = {"numero": "+573001234567"}
    assert (
        await app_client.post(f"{_API}/{cid}/access/contacts", headers=h, json=cuerpo)
    ).status_code == 201

    r = await app_client.post(
        f"{_API}/{cid}/access/contacts", headers=h, json={"numero": "+57 300-123-4567"}
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "contacto_duplicado"
    assert len(await _contactos(tid, cid)) == 1


async def test_quitar_un_contacto_marca_deleted_at_lo_audita_y_permite_agregarlo_de_nuevo(
    app_client,
) -> None:
    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "manual")
    h = await api_headers(app_client, tid)
    r = await app_client.post(
        f"{_API}/{cid}/access/contacts", headers=h, json={"numero": "+573001234567"}
    )
    contacto = r.json()["id"]

    assert (
        await app_client.delete(f"{_API}/{cid}/access/contacts/{contacto}", headers=h)
    ).status_code == 204
    [fila] = await _contactos(tid, cid)
    assert fila["deleted_at"] is not None  # baja lógica: la fila sigue
    assert len(await _auditoria(tid, "connection.contact_removed")) == 1
    assert (
        await app_client.delete(f"{_API}/{cid}/access/contacts/{contacto}", headers=h)
    ).status_code == 404
    assert (
        await app_client.post(
            f"{_API}/{cid}/access/contacts", headers=h, json={"numero": "+573001234567"}
        )
    ).status_code == 201


async def test_el_contacto_dado_de_baja_deja_de_poder_escribir(app_client, monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "manual")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    r = await app_client.post(
        f"{_API}/{cid}/access/contacts", headers=h, json={"numero": "+573001234567"}
    )
    await app_client.delete(f"{_API}/{cid}/access/contacts/{r.json()['id']}", headers=h)

    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001234567", provider="meta"))

    assert await _clientes(tid, "whatsapp:+573001234567") == 0
    assert len(await _rechazos(tid, cid)) == 1


async def test_twilio_tambien_se_autoriza_por_numero(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    cid = await _twilio(tid)
    h = await api_headers(app_client, tid)
    r = await app_client.post(
        f"{_API}/{cid}/access/contacts", headers=h, json={"numero": "+14155552671"}
    )
    assert r.status_code == 201 and r.json()["external_id"] == "whatsapp:+14155552671"


async def test_numeros_invalidos_o_sin_indicativo_se_rechazan(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "manual")
    h = await api_headers(app_client, tid)
    for malo in ("3001234567", "+57abc", "+0123456789"):
        r = await app_client.post(f"{_API}/{cid}/access/contacts", headers=h, json={"numero": malo})
        assert r.status_code == 422, malo
    assert await _contactos(tid, cid) == []


async def test_en_qr_y_telegram_no_se_agrega_por_numero_y_se_indica_el_codigo(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    qr, _ = await _conexion(tid, "waweb")
    tg, _ = await _telegram(tid)
    h = await api_headers(app_client, tid)
    for cid in (qr, tg):
        r = await app_client.post(
            f"{_API}/{cid}/access/contacts", headers=h, json={"numero": "+573001234567"}
        )
        assert r.status_code == 409 and r.json()["error"]["code"] == "usar_codigo"
        assert await _contactos(tid, cid) == []


async def test_el_cuerpo_es_cerrado(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "manual")
    h = await api_headers(app_client, tid)
    r = await app_client.post(
        f"{_API}/{cid}/access/contacts",
        headers=h,
        json={"numero": "+573001234567", "external_id": "otro"},
    )
    assert r.status_code == 422


async def test_sin_sesion_no_se_cambia_la_lista(app_client) -> None:
    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "manual")
    for r in (
        await app_client.post(f"{_API}/{cid}/access/contacts", json={"numero": "+573001234567"}),
        await app_client.post(f"{_API}/{cid}/access/link-code"),
        await app_client.delete(f"{_API}/{cid}/access/contacts/{uuid.uuid4()}"),
    ):
        assert r.status_code in (401, 403)


async def test_la_conexion_de_otro_negocio_no_se_toca(app_client) -> None:
    a = await _negocio(plan="empresarial")
    b = await _negocio(plan="empresarial")
    cid_b, _ = await _conexion(b, "manual")
    h = await api_headers(app_client, a)
    r = await app_client.post(
        f"{_API}/{cid_b}/access/contacts", headers=h, json={"numero": "+573001234567"}
    )
    assert r.status_code == 404
    assert (await app_client.post(f"{_API}/{cid_b}/access/link-code", headers=h)).status_code == 404
    assert await _contactos(b, cid_b) == []


# ================================================================ API: código
async def test_el_codigo_solo_se_genera_en_una_conexion_restringida_de_qr_o_telegram(
    app_client,
) -> None:
    tid = await _negocio(plan="empresarial")
    qr, _ = await _conexion(tid, "waweb")
    meta, _ = await _conexion(tid, "manual")
    h = await api_headers(app_client, tid)

    r = await app_client.post(f"{_API}/{qr}/access/link-code", headers=h)  # aún pública
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_restringida"

    await _acceso(tid, meta, "restringido")
    r = await app_client.post(f"{_API}/{meta}/access/link-code", headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "usar_numero"

    await _acceso(tid, qr, "restringido")
    r = await app_client.post(f"{_API}/{qr}/access/link-code", headers=h)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert len(r.json()["codigo"]) == 8 and 0 < r.json()["expira_en_s"] <= 900


async def test_el_codigo_no_queda_en_redis_ni_en_la_auditoria_en_claro(app_client) -> None:
    from core.memory.working import get_redis

    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    codigo = await _codigo(app_client, h, cid)

    claves = [
        k.decode() if isinstance(k, bytes) else k
        async for k in get_redis().scan_iter(f"acceso:vinculo:{tid}:{cid}:*")
    ]
    assert claves and not any(codigo in k for k in claves)
    [a] = await _auditoria(tid, "connection.link_code_created")
    assert codigo not in str(a)


async def test_un_codigo_nuevo_invalida_el_anterior(app_client, monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    viejo = await _codigo(app_client, h, cid)
    nuevo = await _codigo(app_client, h, cid)

    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110000", content=viejo))
    assert await _contactos(tid, cid) == []
    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110001", content=nuevo))
    assert [c["external_id"] for c in await _contactos(tid, cid)] == ["whatsapp:+573001110001"]


# ================================================================ vínculo
async def test_el_codigo_vincula_con_el_lid_de_qr_sin_crear_cliente_conversacion_ni_cuota(
    app_client, monkeypatch
) -> None:
    from core.orchestrator import consumer

    _inmediato(monkeypatch)
    _sin_llm(monkeypatch)

    async def _sin_cuota(*_a: Any, **_k: Any) -> None:
        raise AssertionError("se gastó cuota al vincular")

    monkeypatch.setattr(consumer, "enforce_metric", _sin_cuota)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    codigo = await _codigo(app_client, h, cid)
    lid = "whatsapp:123456789012345@lid"

    await _entrar(tid, _campos(tid, cid, ext, lid, content=codigo.lower()))

    [c] = await _contactos(tid, cid)
    assert c["external_id"] == lid and c["canal"] == "whatsapp" and c["creado_por"] is not None
    assert await _clientes(tid, lid) == 0
    assert await _cuenta(tid, "conversations") == 0 and await _cuenta(tid, "messages") == 0
    assert await _rechazos(tid, cid) == []
    [a] = await _auditoria(tid, "acceso_vinculado")
    assert a["input"]["external_id"] == lid and codigo not in str(a)


async def test_despues_de_vincularse_la_persona_atiende_como_cliente(
    app_client, monkeypatch
) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    remitente = "whatsapp:+573004445566"
    await _entrar(tid, _campos(tid, cid, ext, remitente, content=await _codigo(app_client, h, cid)))
    assert await _clientes(tid, remitente) == 0

    await _entrar(tid, _campos(tid, cid, ext, remitente, content="hola"))
    assert await _clientes(tid, remitente) == 1


async def test_telegram_se_vincula_con_el_id_crudo_y_acepta_start(app_client, monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _telegram(tid)
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    codigo = await _codigo(app_client, h, cid)

    await _entrar(tid, _tg(tid, cid, ext, "7001234567", f"/start {codigo}"))

    [c] = await _contactos(tid, cid)
    assert c["external_id"] == "7001234567" and c["canal"] == "telegram"


async def test_un_codigo_se_usa_una_sola_vez(app_client, monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    codigo = await _codigo(app_client, h, cid)
    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110001", content=codigo))
    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110002", content=codigo))

    assert [c["external_id"] for c in await _contactos(tid, cid)] == ["whatsapp:+573001110001"]
    assert len(await _rechazos(tid, cid)) == 1  # el segundo es un rechazo normal


async def test_dos_mensajes_simultaneos_con_el_mismo_codigo_dejan_un_solo_contacto(
    app_client, monkeypatch
) -> None:
    import asyncio

    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    codigo = await _codigo(app_client, h, cid)
    await asyncio.gather(
        _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110001", content=codigo)),
        _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110002", content=codigo)),
    )
    assert len(await _contactos(tid, cid)) == 1


async def test_un_codigo_vencido_o_desconocido_no_autoriza_y_es_un_rechazo_normal(
    app_client, monkeypatch
) -> None:
    from core.memory.working import get_redis

    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    vencido = await _codigo(app_client, h, cid)
    redis = get_redis()
    async for k in redis.scan_iter(f"acceso:vinculo:{tid}:{cid}:*"):
        await redis.delete(k)  # lo que haría el TTL

    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110001", content=vencido))
    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110002", content="ZZZZ2222"))

    assert await _contactos(tid, cid) == []
    assert len(await _rechazos(tid, cid)) == 2


async def test_fuerza_bruta_tras_el_tope_ni_el_codigo_correcto_vincula(
    app_client, monkeypatch
) -> None:
    from core.gateway import acceso

    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    codigo = await _codigo(app_client, h, cid)
    atacante = "whatsapp:+573009990000"
    for i in range(acceso.TOPE_INTENTOS_POR_REMITENTE_HORA):
        await _entrar(
            tid, _campos(tid, cid, ext, atacante, content=f"AAAA{i + 2:04d}".replace("0", "A"))
        )

    await _entrar(
        tid, _campos(tid, cid, ext, atacante, content=codigo)
    )  # ya bloqueado: el correcto tampoco
    assert await _contactos(tid, cid) == []
    # el código sigue vivo para quien sí lo tiene
    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110001", content=codigo))
    assert len(await _contactos(tid, cid)) == 1


async def test_en_meta_y_twilio_un_mensaje_con_forma_de_codigo_no_vincula(
    app_client, monkeypatch
) -> None:
    from core.memory.working import get_redis

    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "manual")  # Meta
    await _acceso(tid, cid, "restringido")
    codigo = "ABCD2345"
    redis = get_redis()
    from core.gateway import acceso

    await redis.set(
        acceso._clave_codigo(tid, cid, acceso._firma_del_codigo(tid, cid, codigo)), "{}", ex=600
    )

    await _entrar(
        tid, _campos(tid, cid, ext, "whatsapp:+573001110001", provider="meta", content=codigo)
    )

    assert await _contactos(tid, cid) == []
    assert (
        await redis.exists(
            acceso._clave_codigo(tid, cid, acceso._firma_del_codigo(tid, cid, codigo))
        )
        == 1
    )  # intacto


async def test_un_codigo_de_una_conexion_no_vale_en_otra_del_mismo_negocio(
    app_client, monkeypatch
) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    a, ext_a = await _conexion(tid, "waweb")
    b, ext_b = await _telegram(tid)
    await _acceso(tid, a, "restringido")
    await _acceso(tid, b, "restringido")
    h = await api_headers(app_client, tid)
    codigo = await _codigo(app_client, h, a)

    await _entrar(tid, _tg(tid, b, ext_b, "7001234567", codigo))
    assert await _contactos(tid, b) == []
    await _entrar(tid, _campos(tid, a, ext_a, "whatsapp:+573001110001", content=codigo))
    assert len(await _contactos(tid, a)) == 1


async def test_un_codigo_de_un_negocio_no_vale_en_otro(app_client, monkeypatch) -> None:
    _inmediato(monkeypatch)
    t1 = await _negocio(plan="empresarial")
    t2 = await _negocio(plan="empresarial")
    c1, _ = await _conexion(t1, "waweb")
    c2, ext2 = await _conexion(t2, "waweb")
    await _acceso(t1, c1, "restringido")
    await _acceso(t2, c2, "restringido")
    codigo = await _codigo(app_client, await api_headers(app_client, t1), c1)

    await _entrar(t2, _campos(t2, c2, ext2, "whatsapp:+573001110001", content=codigo))
    assert await _contactos(t2, c2) == [] and await _contactos(t1, c1) == []


async def test_un_mensaje_con_media_no_vincula_aunque_el_texto_sea_el_codigo(
    app_client, monkeypatch
) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    codigo = await _codigo(app_client, await api_headers(app_client, tid), cid)
    media = '[{"redis_key": "waweb:media:x", "mime": "image/jpeg"}]'
    await _entrar(
        tid, _campos(tid, cid, ext, "whatsapp:+573001110001", content=codigo, media=media)
    )
    assert await _contactos(tid, cid) == []


async def test_un_autorizado_que_envia_algo_con_forma_de_codigo_no_lo_consume(
    app_client, monkeypatch
) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    await _entrar(
        tid,
        _campos(tid, cid, ext, "whatsapp:+573001110001", content=await _codigo(app_client, h, cid)),
    )
    codigo = await _codigo(app_client, h, cid)

    await _entrar(
        tid, _campos(tid, cid, ext, "whatsapp:+573001110001", content=codigo)
    )  # ya autorizado: turno normal
    await _entrar(
        tid, _campos(tid, cid, ext, "whatsapp:+573001110002", content=codigo)
    )  # y el código sigue vivo
    assert len(await _contactos(tid, cid)) == 2


async def test_con_redis_caido_no_se_vincula_ni_se_audita(app_client, monkeypatch) -> None:
    from core.gateway import acceso

    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    codigo = await _codigo(app_client, await api_headers(app_client, tid), cid)

    async def _cae(*_a: Any, **_k: Any) -> bool:
        return True  # lo que devuelve `hit(..., fail_closed=True)` con Redis caído: supera el cupo

    monkeypatch.setattr(acceso, "hit", _cae)
    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110001", content=codigo))  # no lanza

    assert await _contactos(tid, cid) == [] and await _auditoria(tid, "acceso_vinculado") == []


async def test_si_la_base_falla_el_codigo_no_se_gasta(app_client, monkeypatch) -> None:
    from core.gateway import acceso

    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    codigo = await _codigo(app_client, await api_headers(app_client, tid), cid)
    original = acceso.esta_autorizado

    llamadas = {"n": 0}

    async def _falla(*a: Any, **k: Any) -> bool:
        llamadas["n"] += 1
        if llamadas["n"] == 1:  # el corte del consumer decide normal; la base cae al vincular
            return await original(*a, **k)
        raise RuntimeError("base caída")

    monkeypatch.setattr(acceso, "esta_autorizado", _falla)
    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110001", content=codigo))
    assert await _contactos(tid, cid) == []

    monkeypatch.setattr(
        acceso, "esta_autorizado", original
    )  # la base vuelve: el mismo código sirve
    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110002", content=codigo))
    assert [c["external_id"] for c in await _contactos(tid, cid)] == ["whatsapp:+573001110002"]


async def test_dos_pedidos_simultaneos_dejan_un_solo_codigo_vivo(app_client) -> None:
    import asyncio

    from core.memory.working import get_redis

    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    await asyncio.gather(
        *[app_client.post(f"{_API}/{cid}/access/link-code", headers=h) for _ in range(5)]
    )

    vivas = [k async for k in get_redis().scan_iter(f"acceso:vinculo:{tid}:{cid}:*")]
    assert len(vivas) == 2  # el código vigente y su puntero `vigente`


async def test_pasar_a_publico_invalida_el_codigo_vigente(app_client, monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    h = await api_headers(app_client, tid)
    codigo = await _codigo(app_client, h, cid)
    await app_client.put(
        f"/api/v1/admin/connections/{cid}/access", headers=h, json={"acceso": "publico"}
    )
    await app_client.put(
        f"/api/v1/admin/connections/{cid}/access", headers=h, json={"acceso": "restringido"}
    )

    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001110001", content=codigo))
    assert await _contactos(tid, cid) == []
