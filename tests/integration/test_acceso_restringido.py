"""HU-PERS-01 · Acceso restringido a una conexión (ADR-0228, SPEC-61).

- **Corte:** en una conexión `restringida`, un remitente que no está en sus contactos autorizados se descarta al inicio
  de `_resolve_conversation`: sin cliente, sin conversación, sin mensaje, sin cuota `clientes` y sin LLM.
- **Silencio auditado:** el rechazo queda en `audit_log` con un tope por remitente y hora, y otro por conexión.
- **Autorizado:** atiende como cualquier cliente (cuenta en la cuota) y no genera lead base.
- **Aislamiento:** la autorización es de una conexión de un negocio; no vale en otra conexión ni en otro negocio.

El LLM es uno que falla si lo llaman: nunca hay LLM real.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from _api_helpers import uniq
from sqlalchemy import text
from test_kernel_ingress import _filas, _inmediato, _negocio, _sin_llm
from test_pausa_conexion_propia import _conexion

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,  # guarda de acceso por conexión y aislamiento entre negocios
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


# ---------------------------------------------------------------- helpers
async def _acceso(tid: uuid.UUID, cid: uuid.UUID, acceso: str) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            await session.execute(
                text("UPDATE channel_connections SET acceso = :a WHERE id = :c AND tenant_id = :t"),
                {"a": acceso, "c": cid, "t": tid},
            )


async def _autorizar(
    tid: uuid.UUID, cid: uuid.UUID, external_id: str, *, canal: str = "whatsapp", borrado: bool = False
) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            await session.execute(
                text(
                    "INSERT INTO connection_authorized_contacts "
                    "(tenant_id, connection_id, canal, external_id, etiqueta, deleted_at) "
                    "VALUES (:t, :c, :canal, :e, 'Yo', CASE WHEN :b THEN now() END)"
                ),
                {"t": tid, "c": cid, "canal": canal, "e": external_id, "b": borrado},
            )


def _campos(tid: uuid.UUID, cid: uuid.UUID, external_id: str, remitente: str, **extra: str) -> dict[str, str]:
    return {
        "tenant_id": str(tid),
        "provider": "waweb",
        "channel": "whatsapp",
        "external_message_id": uniq("wamid"),
        "customer_external_id": remitente,
        "customer_name": "Quien escribe",
        "content": "hola, ¿están?",
        "connection_external_id": external_id,
        "connection_id": str(cid),
        "media": "[]",
        "media_context": "",
        **extra,
    }


async def _entrar(tid: uuid.UUID, campos: dict[str, str]) -> None:
    from core.orchestrator import consumer
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await consumer._handle_inbound_scoped(campos)


async def _cuenta(tid: uuid.UUID, tabla: str, **donde: Any) -> int:
    condicion = " AND ".join(f"{k} = :{k}" for k in donde) or "true"
    filas = await _filas(tid, f"SELECT count(*) AS n FROM {tabla} WHERE tenant_id = :t AND {condicion}", t=tid, **donde)
    return int(filas[0]["n"])


async def _clientes(tid: uuid.UUID, remitente: str) -> int:
    return await _cuenta(tid, "customers", external_id=remitente)


async def _rechazos(tid: uuid.UUID, cid: uuid.UUID) -> list[dict[str, Any]]:
    return await _filas(
        tid,
        "SELECT actor, input, conversation_id FROM audit_log "
        "WHERE tenant_id = :t AND action = 'acceso_rechazado' AND input->>'connection_id' = :c",
        t=tid,
        c=str(cid),
    )


# ---------------------------------------------------------------- publico (como hoy)
async def test_una_conexion_nueva_es_publica_y_atiende_a_cualquiera(monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    [fila] = await _filas(tid, "SELECT acceso FROM channel_connections WHERE id = :c", c=cid)
    assert fila["acceso"] == "publico"

    remitente = f"whatsapp:+57{uuid.uuid4().int % 10**10:010d}"
    await _entrar(tid, _campos(tid, cid, ext, remitente))
    assert await _clientes(tid, remitente) == 1


# ---------------------------------------------------------------- corte
async def test_un_remitente_no_autorizado_no_crea_nada_ni_gasta_cuota_ni_llama_al_llm(monkeypatch) -> None:
    from core.orchestrator import consumer

    _inmediato(monkeypatch)
    _sin_llm(monkeypatch)

    async def _sin_cuota(*_a: Any, **_k: Any) -> None:
        raise AssertionError("se gastó cuota por un remitente rechazado")

    monkeypatch.setattr(consumer, "enforce_metric", _sin_cuota)

    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    await _autorizar(tid, cid, "whatsapp:+573001112233")
    intruso = "whatsapp:+573009998877"

    await _entrar(tid, _campos(tid, cid, ext, intruso))

    assert await _clientes(tid, intruso) == 0
    assert await _cuenta(tid, "conversations") == 0
    assert await _cuenta(tid, "messages") == 0
    assert await _cuenta(tid, "core_decisions") == 0
    assert len(await _rechazos(tid, cid)) == 1


async def test_el_rechazo_deja_en_la_auditoria_la_conexion_el_canal_y_el_remitente(monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    intruso = "whatsapp:+573009998877"

    await _entrar(tid, _campos(tid, cid, ext, intruso))

    [rechazo] = await _rechazos(tid, cid)
    assert rechazo["conversation_id"] is None
    assert rechazo["input"]["canal"] == "whatsapp"
    assert rechazo["input"]["remitente"] == intruso
    assert rechazo["input"]["connection_id"] == str(cid)


async def test_el_tope_por_remitente_impide_llenar_la_tabla_de_auditoria(monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    insistente = f"whatsapp:+57{uuid.uuid4().int % 10**10:010d}"

    for _ in range(8):
        await _entrar(tid, _campos(tid, cid, ext, insistente))

    assert len(await _rechazos(tid, cid)) == 3  # tope por remitente y hora
    assert await _clientes(tid, insistente) == 0


async def test_el_tope_por_conexion_frena_a_quien_cambia_de_identidad(monkeypatch) -> None:
    from core.gateway import acceso

    _inmediato(monkeypatch)
    monkeypatch.setattr(acceso, "TOPE_RECHAZOS_POR_CONEXION_HORA", 5)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")

    for i in range(12):
        await _entrar(tid, _campos(tid, cid, ext, f"whatsapp:+5730000000{i:02d}"))

    assert len(await _rechazos(tid, cid)) == 5


async def test_un_rechazo_borra_la_media_que_el_conector_dejo_en_redis(monkeypatch) -> None:
    from core.memory.working import get_redis

    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    clave = f"waweb:media:{tid}:{uniq('w')}:0"
    await get_redis().set(clave, "Zm90bw==", ex=600)
    media = f'[{{"type": "image/jpeg", "redis_key": "{clave}", "bytes": 4}}]'

    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573009998877", media=media))

    assert await get_redis().exists(clave) == 0


# ---------------------------------------------------------------- autorizado
async def test_un_contacto_autorizado_atiende_y_cuenta_en_la_cuota_de_clientes(monkeypatch) -> None:
    from core.orchestrator import consumer

    _inmediato(monkeypatch)
    cuotas: list[str] = []
    original = consumer.enforce_metric

    async def _cuenta_cuota(tenant_id: Any, metrica: str, **k: Any) -> None:
        cuotas.append(metrica)
        await original(tenant_id, metrica, **k)

    monkeypatch.setattr(consumer, "enforce_metric", _cuenta_cuota)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    yo = "whatsapp:+573001112233"
    await _autorizar(tid, cid, yo)

    await _entrar(tid, _campos(tid, cid, ext, yo))

    assert await _clientes(tid, yo) == 1
    assert await _cuenta(tid, "conversations") == 1
    assert await _cuenta(tid, "messages", direction="inbound") == 1
    assert cuotas.count("clientes") == 1
    assert await _rechazos(tid, cid) == []


async def test_un_contacto_autorizado_no_genera_lead_base_en_una_conexion_restringida(monkeypatch) -> None:
    from core.leads.asegurar import asegurar_en_el_turno
    from core.orchestrator import consumer
    from core.shared.tenant import tenant_scope

    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    yo = "whatsapp:+573001112233"
    await _autorizar(tid, cid, yo)

    async with tenant_scope(tid):
        conversation, customer, _ = await consumer._resolve_conversation(_campos(tid, cid, ext, yo))
        assert await asegurar_en_el_turno(None, customer, conversation) is False
    assert await _cuenta(tid, "leads") == 0


async def test_en_una_conexion_publica_el_lead_base_se_sigue_creando(monkeypatch) -> None:
    from core.leads.asegurar import asegurar_en_el_turno
    from core.orchestrator import consumer
    from core.shared.tenant import tenant_scope

    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    cliente = f"whatsapp:+57{uuid.uuid4().int % 10**10:010d}"

    async with tenant_scope(tid):
        conversation, customer, _ = await consumer._resolve_conversation(_campos(tid, cid, ext, cliente))
        assert await asegurar_en_el_turno(None, customer, conversation) is True
    assert await _cuenta(tid, "leads") == 1


# ---------------------------------------------------------------- sin contactos / borrados
async def test_una_conexion_restringida_sin_contactos_no_atiende_a_nadie(monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")

    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+573001112233"))

    assert await _cuenta(tid, "customers") == 0
    assert len(await _rechazos(tid, cid)) == 1


async def test_un_contacto_dado_de_baja_ya_no_esta_autorizado(monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    ex = "whatsapp:+573001112233"
    await _autorizar(tid, cid, ex, borrado=True)

    await _entrar(tid, _campos(tid, cid, ext, ex))

    assert await _clientes(tid, ex) == 0


async def test_pasar_a_restringido_no_borra_las_conversaciones_anteriores(monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    viejo = f"whatsapp:+57{uuid.uuid4().int % 10**10:010d}"
    await _entrar(tid, _campos(tid, cid, ext, viejo))
    assert await _cuenta(tid, "conversations") == 1

    await _acceso(tid, cid, "restringido")
    await _entrar(tid, _campos(tid, cid, ext, viejo))  # ya no está autorizado: se corta

    assert await _cuenta(tid, "conversations") == 1
    assert await _cuenta(tid, "messages", direction="inbound") == 1


# ---------------------------------------------------------------- identificadores por canal
async def test_la_comparacion_es_exacta_con_el_id_que_entrega_el_canal(monkeypatch) -> None:
    """Un LID autorizado se reconoce como LID; el mismo número sin servidor o con otro formato no pasa."""
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    lid = "whatsapp:988877766655544@lid"
    await _autorizar(tid, cid, lid)

    await _entrar(tid, _campos(tid, cid, ext, lid))
    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:+988877766655544"))
    await _entrar(tid, _campos(tid, cid, ext, "whatsapp:988877766655544"))

    assert await _clientes(tid, lid) == 1
    assert await _clientes(tid, "whatsapp:+988877766655544") == 0
    assert await _clientes(tid, "whatsapp:988877766655544") == 0


async def test_el_canal_del_contacto_tambien_cuenta(monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid, ext = await _conexion(tid, "waweb")
    await _acceso(tid, cid, "restringido")
    await _autorizar(tid, cid, "123456789", canal="telegram")

    await _entrar(tid, _campos(tid, cid, ext, "123456789"))  # llega por whatsapp, el contacto es de telegram

    assert await _clientes(tid, "123456789") == 0


# ---------------------------------------------------------------- aislamiento
async def test_la_autorizacion_de_un_negocio_no_vale_en_otro(monkeypatch) -> None:
    _inmediato(monkeypatch)
    a = await _negocio(plan="empresarial")
    b = await _negocio(plan="empresarial")
    cid_a, ext_a = await _conexion(a, "waweb")
    cid_b, ext_b = await _conexion(b, "waweb")
    await _acceso(a, cid_a, "restringido")
    await _acceso(b, cid_b, "restringido")
    mismo = "whatsapp:+573001112233"
    await _autorizar(a, cid_a, mismo)

    await _entrar(a, _campos(a, cid_a, ext_a, mismo))
    await _entrar(b, _campos(b, cid_b, ext_b, mismo))

    assert await _clientes(a, mismo) == 1
    assert await _clientes(b, mismo) == 0
    assert len(await _rechazos(b, cid_b)) == 1


async def test_la_autorizacion_de_una_conexion_no_vale_en_otra_del_mismo_negocio(monkeypatch) -> None:
    _inmediato(monkeypatch)
    tid = await _negocio(plan="empresarial")
    cid_1, _ = await _conexion(tid, "waweb")
    cid_2, ext_2 = await _conexion(tid, "manual")
    await _acceso(tid, cid_1, "restringido")
    await _acceso(tid, cid_2, "restringido")
    yo = "whatsapp:+573001112233"
    await _autorizar(tid, cid_1, yo)

    await _entrar(tid, _campos(tid, cid_2, ext_2, yo, provider="meta"))

    assert await _clientes(tid, yo) == 0
    assert len(await _rechazos(tid, cid_2)) == 1


async def test_un_negocio_no_puede_autorizar_en_la_conexion_de_otro() -> None:
    """La clave foránea compuesta `(tenant_id, connection_id)` lo impide aunque la RLS ya oculte la fila."""
    from sqlalchemy.exc import IntegrityError

    a = await _negocio(plan="empresarial")
    b = await _negocio(plan="empresarial")
    cid_b, _ = await _conexion(b, "waweb")
    with pytest.raises(IntegrityError):
        await _autorizar(a, cid_b, "whatsapp:+573001112233")


async def test_la_tabla_de_contactos_tiene_rls_forzada_y_no_hay_duplicados_vivos() -> None:
    from sqlalchemy.exc import IntegrityError

    tid = await _negocio(plan="empresarial")
    cid, _ = await _conexion(tid, "waweb")
    filas = await _filas(
        tid,
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'connection_authorized_contacts'",
    )
    assert (filas[0]["relrowsecurity"], filas[0]["relforcerowsecurity"]) == (True, True)

    await _autorizar(tid, cid, "whatsapp:+573001112233")
    with pytest.raises(IntegrityError):
        await _autorizar(tid, cid, "whatsapp:+573001112233")
    await _autorizar(tid, cid, "whatsapp:+573001112233", borrado=True)  # uno dado de baja no choca


async def test_la_aplicacion_no_puede_borrar_fisicamente_un_contacto() -> None:
    tid = await _negocio(plan="empresarial")
    filas = await _filas(
        tid,
        "SELECT has_table_privilege('app_runtime', 'connection_authorized_contacts', 'DELETE') AS borra, "
        "has_table_privilege('app_runtime', 'connection_authorized_contacts', 'UPDATE') AS edita",
    )
    assert (filas[0]["borra"], filas[0]["edita"]) == (False, True)
