"""Atribución del código de referido (HU-REF-06, ADR-0214 §4) contra Postgres y Redis reales.

- El código tiene que estar LITERAL en un mensaje ENTRANTE de ESA conversación (de un token completo).
- Reemplazo del código vigente, `ya_registrado`, programa apagado, cliente con negocio, límites y vendedor.
- Aislamiento: la atribución vive en el vendedor; otro negocio no la ve ni puede usar sus mensajes.
"""

from __future__ import annotations

import os
import random
import uuid

import pytest
from sqlalchemy import select, text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

@pytest.fixture(autouse=True)
async def _sin_datos_del_formulario():
    """Lo que dejan los tests de HU-REF-18 haría que la bajada de 0167 se negara en otros tests de migración."""
    from _referidos_limpieza import vaciar_formulario

    yield
    await vaciar_formulario()


def _codigo() -> str:
    return "".join(random.choices(ALFABETO, k=8))


async def _tenant(nombre: str):
    from core.db.models import Tenant
    from core.db.session import get_session

    tid = uuid.uuid4()
    async with get_session() as session:
        session.add(Tenant(id=tid, name=nombre, slug=f"{nombre}-{tid.hex[:8]}".lower(), status="active"))
    return tid


@pytest.fixture
async def vendedor(monkeypatch: pytest.MonkeyPatch):
    from core.config import get_settings
    from core.referrals import programa

    vid = await _tenant("vendedor-ref06")
    monkeypatch.setenv("PROVISIONING_SELLER_TENANTS", str(vid))
    get_settings.cache_clear()
    await programa.fijar_activo(vid, encender=True, motivo="prueba", por="test")
    yield vid
    # El programa se despliega apagado y otros tests (`mi-codigo`) lo esperan así: no se deja encendido.
    await programa.fijar_activo(vid, encender=False, motivo="prueba", por="test")
    get_settings.cache_clear()


@pytest.fixture
async def referidor():
    """Un negocio con un código de referido activo."""
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    rid = await _tenant("referidor-ref06")
    codigo = _codigo()
    async with tenant_scope(rid):
        async with get_session() as session:
            await session.execute(
                text("insert into referral_codes (tenant_id, codigo) values (:t, :c)"), {"t": rid, "c": codigo}
            )
    return rid, codigo


async def _chat(tenant: uuid.UUID, *mensajes: tuple[str, str]):
    """(customer_id, conversation_id) con los mensajes `(direction, content)`."""
    from core.db.models import Conversation, Customer, Message
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    cid, vid = uuid.uuid4(), uuid.uuid4()
    async with tenant_scope(tenant):
        async with get_session() as session:
            session.add(Customer(id=cid, tenant_id=tenant, channel="whatsapp", external_id=f"whatsapp:+57{cid.int % 10**10}"))
            await session.flush()
            session.add(Conversation(id=vid, tenant_id=tenant, customer_id=cid))
            await session.flush()
            for direccion, contenido in mensajes:
                session.add(
                    Message(
                        tenant_id=tenant,
                        conversation_id=vid,
                        direction=direccion,
                        sender_type="customer" if direccion == "inbound" else "agent",
                        content=contenido,
                    )
                )
    return cid, vid


async def _registrar(vendedor, cid, vid, codigo):
    from core.referrals.atribucion import registrar_atribucion

    return await registrar_atribucion(vendedor=vendedor, customer_id=cid, conversation_id=vid, codigo=codigo)


async def _atribuciones(tenant: uuid.UUID, cid: uuid.UUID) -> list:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant):
        async with get_session() as session:
            return list(
                (
                    await session.execute(
                        text(
                            "select codigo, estado, referidor_tenant_id, vence_en, conversation_id, origen "
                            "from referral_attributions where customer_id = :c order by created_at"
                        ),
                        {"c": cid},
                    )
                ).all()
            )


async def test_registra_el_codigo_escrito_por_el_prospecto(vendedor, referidor) -> None:
    from core.referrals import programa

    rid, codigo = referidor
    escrito = f"hola, mi código de referido es {codigo[:4].lower()}-{codigo[4:].lower()}."
    cid, vid = await _chat(vendedor, ("inbound", escrito))
    assert await _registrar(vendedor, cid, vid, codigo) == "registrado"
    (fila,) = await _atribuciones(vendedor, cid)
    assert (fila.codigo, fila.estado, fila.referidor_tenant_id, fila.conversation_id) == (codigo, "vigente", rid, vid)
    dias = (await programa.leer(vendedor))["vigencia_atribucion_dias"]
    from datetime import UTC, datetime

    assert abs((fila.vence_en - datetime.now(UTC)).total_seconds() - dias * 86400) < 120


async def test_el_modelo_puede_pasar_el_codigo_en_minusculas_o_con_espacios(vendedor, referidor) -> None:
    _, codigo = referidor
    cid, vid = await _chat(vendedor, ("inbound", f"mi código {codigo}"))
    assert await _registrar(vendedor, cid, vid, f" {codigo[:4].lower()} {codigo[4:].lower()} ") == "registrado"


async def test_codigo_que_no_esta_en_el_chat_es_invalido_y_no_registra(vendedor, referidor) -> None:
    _, codigo = referidor
    cid, vid = await _chat(vendedor, ("inbound", "hola, quiero saber de los planes"))
    assert await _registrar(vendedor, cid, vid, codigo) == "invalido"
    assert await _atribuciones(vendedor, cid) == []


async def test_el_codigo_dicho_por_el_asistente_no_cuenta(vendedor, referidor) -> None:
    _, codigo = referidor
    cid, vid = await _chat(vendedor, ("outbound", f"¿Tienes un código? por ejemplo {codigo}"), ("inbound", "no tengo"))
    assert await _registrar(vendedor, cid, vid, codigo) == "invalido"


async def test_un_token_mas_largo_no_contiene_el_codigo(vendedor, referidor) -> None:
    _, codigo = referidor
    cid, vid = await _chat(vendedor, ("inbound", f"mi pedido es {codigo}ZZ"), ("inbound", f"y también ZZ{codigo}"))
    assert await _registrar(vendedor, cid, vid, codigo) == "invalido"


async def test_codigo_con_forma_valida_que_no_existe_es_invalido(vendedor) -> None:
    codigo = _codigo()
    cid, vid = await _chat(vendedor, ("inbound", f"mi código es {codigo}"))
    assert await _registrar(vendedor, cid, vid, codigo) == "invalido"
    assert await _registrar(vendedor, cid, vid, "no es un código") == "invalido"
    assert await _registrar(vendedor, cid, vid, None) == "invalido"


async def test_el_propio_codigo_del_vendedor_es_invalido(vendedor) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    codigo = _codigo()
    async with tenant_scope(vendedor):
        async with get_session() as session:
            await session.execute(
                text("insert into referral_codes (tenant_id, codigo) values (:t, :c)"), {"t": vendedor, "c": codigo}
            )
    cid, vid = await _chat(vendedor, ("inbound", f"código {codigo}"))
    assert await _registrar(vendedor, cid, vid, codigo) == "invalido"


async def test_programa_apagado_responde_no_disponible_sin_registrar(vendedor, referidor) -> None:
    from core.referrals import programa

    _, codigo = referidor
    await programa.fijar_activo(vendedor, encender=False, motivo="prueba", por="test")
    cid, vid = await _chat(vendedor, ("inbound", f"código {codigo}"))
    assert await _registrar(vendedor, cid, vid, codigo) == "no_disponible"
    assert await _atribuciones(vendedor, cid) == []


async def test_un_negocio_que_no_es_vendedor_responde_no_disponible(vendedor, referidor) -> None:
    _, codigo = referidor
    otro = await _tenant("otro-ref06")
    cid, vid = await _chat(otro, ("inbound", f"código {codigo}"))
    assert await _registrar(otro, cid, vid, codigo) == "no_disponible"
    assert await _atribuciones(otro, cid) == []


async def test_segundo_codigo_reemplaza_al_anterior_y_el_mismo_es_ya_registrado(vendedor, referidor) -> None:
    from core.db.models import AuditLog
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    _, uno = referidor
    segundo = await _tenant("referidor2-ref06")
    dos = _codigo()
    async with tenant_scope(segundo):
        async with get_session() as session:
            await session.execute(text("insert into referral_codes (tenant_id, codigo) values (:t, :c)"), {"t": segundo, "c": dos})
    cid, vid = await _chat(vendedor, ("inbound", f"mi código es {uno}"), ("inbound", f"perdón, es {dos}"))
    assert await _registrar(vendedor, cid, vid, uno) == "registrado"
    assert await _registrar(vendedor, cid, vid, uno) == "ya_registrado"
    assert await _registrar(vendedor, cid, vid, dos) == "registrado"
    filas = await _atribuciones(vendedor, cid)
    assert [(f.codigo, f.estado) for f in filas] == [(uno, "descartada"), (dos, "vigente")]
    async with tenant_scope(vendedor):
        async with get_session() as session:
            auditorias = (
                await session.execute(
                    select(AuditLog).where(AuditLog.action == "referido_atribucion_registrada", AuditLog.conversation_id == vid).order_by(AuditLog.created_at)
                )
            ).scalars().all()
    assert [a.output["motivo_descarte"] for a in auditorias] == [None, "reemplazada"]


async def test_cliente_que_ya_tiene_un_negocio_no_se_atribuye_ni_confirma_el_codigo(vendedor, referidor) -> None:
    from core.db.models import ProvisioningRequest
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    _, codigo = referidor
    cid, vid = await _chat(vendedor, ("inbound", f"código {codigo} y otro {_codigo()}"))
    negocio = await _tenant("negocio-del-cliente-ref06")
    async with tenant_scope(vendedor):
        async with get_session() as session:
            session.add(
                ProvisioningRequest(
                    tenant_id=vendedor, referencia=f"ref-{uuid.uuid4().hex[:8]}", customer_id=cid,
                    estado="completado", negocio_tenant_id=negocio, negocio_slug=f"n-{negocio.hex[:8]}",
                )
            )
    # Con código real y con uno inventado la respuesta es la misma: no se confirma si existe.
    assert await _registrar(vendedor, cid, vid, codigo) == "no_disponible"
    assert await _registrar(vendedor, cid, vid, _codigo()) == "no_disponible"
    assert await _atribuciones(vendedor, cid) == []


async def test_sexto_intento_en_la_hora_es_limite(vendedor, referidor) -> None:
    _, codigo = referidor
    cid, vid = await _chat(vendedor, ("inbound", f"código {codigo}"))
    for _ in range(5):
        assert await _registrar(vendedor, cid, vid, _codigo()) == "invalido"
    assert await _registrar(vendedor, cid, vid, codigo) == "limite"
    assert await _atribuciones(vendedor, cid) == []


async def test_diez_atribuciones_al_dia_por_codigo_y_la_onceava_es_limite(vendedor, referidor) -> None:
    _, codigo = referidor
    for _ in range(10):
        cid, vid = await _chat(vendedor, ("inbound", f"código {codigo}"))
        assert await _registrar(vendedor, cid, vid, codigo) == "registrado"
    cid, vid = await _chat(vendedor, ("inbound", f"código {codigo}"))
    assert await _registrar(vendedor, cid, vid, codigo) == "limite"
    assert await _atribuciones(vendedor, cid) == []


async def test_aislamiento_entre_negocios(vendedor, referidor, monkeypatch: pytest.MonkeyPatch) -> None:
    """La atribución vive en el vendedor: otro negocio no la ve y no puede usar los mensajes de una conversación ajena."""
    from core.config import get_settings
    from core.referrals import programa

    _, codigo = referidor
    cid, vid = await _chat(vendedor, ("inbound", f"código {codigo}"))
    assert await _registrar(vendedor, cid, vid, codigo) == "registrado"

    otro_vendedor = await _tenant("vendedor-b-ref06")
    monkeypatch.setenv("PROVISIONING_SELLER_TENANTS", f"{vendedor},{otro_vendedor}")
    get_settings.cache_clear()
    await programa.fijar_activo(otro_vendedor, encender=True, motivo="prueba", por="test")
    # El cliente y la conversación son del vendedor A: bajo el scope de B no existen ni tienen mensajes.
    assert await _atribuciones(otro_vendedor, cid) == []
    assert await _registrar(otro_vendedor, cid, vid, codigo) == "invalido"
    assert await _atribuciones(otro_vendedor, cid) == []
    # Y la fila de A sigue siendo una sola, vigente.
    assert [f.estado for f in await _atribuciones(vendedor, cid)] == ["vigente"]


async def test_alta_en_curso_del_cliente_tampoco_se_reemplaza(vendedor, referidor) -> None:
    from core.db.models import ProvisioningRequest
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    _, codigo = referidor
    cid, vid = await _chat(vendedor, ("inbound", f"código {codigo}"))
    async with tenant_scope(vendedor):
        async with get_session() as session:
            session.add(
                ProvisioningRequest(tenant_id=vendedor, referencia=f"ref-{uuid.uuid4().hex[:8]}", customer_id=cid, estado="en_curso")
            )
    assert await _registrar(vendedor, cid, vid, codigo) == "no_disponible"


# ---------------------------------------------------------------- HU-REF-18: el código llega en el alta de la landing
async def _cliente_sin_chat(tenant: uuid.UUID) -> uuid.UUID:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    cid = uuid.uuid4()
    async with tenant_scope(tenant):
        async with get_session() as session:
            session.add(Customer(id=cid, tenant_id=tenant, channel="web", external_id=f"web:{cid}"))
    return cid


async def _desde_alta(vendedor, cid, codigo):
    from core.referrals.atribucion import registrar_desde_alta

    return await registrar_desde_alta(vendedor=vendedor, customer_id=cid, codigo=codigo)


async def test_ref18_registra_sin_conversacion_con_origen_formulario(vendedor, referidor) -> None:
    rid, codigo = referidor
    cid = await _cliente_sin_chat(vendedor)
    assert await _desde_alta(vendedor, cid, f"{codigo[:4].lower()}-{codigo[4:]}") == "registrado"
    (fila,) = await _atribuciones(vendedor, cid)
    assert (fila.codigo, fila.estado, fila.referidor_tenant_id) == (codigo, "vigente", rid)
    assert (fila.conversation_id, fila.origen) == (None, "formulario")


async def test_ref18_el_reintento_del_mismo_codigo_es_ya_registrado_y_no_duplica(vendedor, referidor) -> None:
    _, codigo = referidor
    cid = await _cliente_sin_chat(vendedor)
    assert await _desde_alta(vendedor, cid, codigo) == "registrado"
    assert await _desde_alta(vendedor, cid, codigo) == "ya_registrado"
    assert len(await _atribuciones(vendedor, cid)) == 1


async def test_ref18_un_codigo_inexistente_o_mal_formado_es_invalido_y_no_registra(vendedor, referidor) -> None:
    cid = await _cliente_sin_chat(vendedor)
    assert await _desde_alta(vendedor, cid, _codigo()) == "invalido"
    assert await _desde_alta(vendedor, cid, "no es un codigo") == "invalido"
    assert await _desde_alta(vendedor, cid, None) == "invalido"
    assert await _atribuciones(vendedor, cid) == []


async def test_ref18_programa_apagado_cliente_con_negocio_y_no_vendedor_no_registran(vendedor, referidor) -> None:
    from core.db.models import ProvisioningRequest
    from core.db.session import get_session
    from core.referrals import programa
    from core.shared.tenant import tenant_scope

    _, codigo = referidor
    cid = await _cliente_sin_chat(vendedor)

    async with tenant_scope(vendedor):
        async with get_session() as session:
            session.add(
                ProvisioningRequest(
                    tenant_id=vendedor, referencia=f"ref-{uuid.uuid4().hex[:8]}", customer_id=cid, estado="en_curso"
                )
            )
    # Igual con código real que con uno inventado: no se confirma si existe.
    assert await _desde_alta(vendedor, cid, codigo) == "no_disponible"
    assert await _desde_alta(vendedor, cid, _codigo()) == "no_disponible"
    assert await _atribuciones(vendedor, cid) == []
    assert await _desde_alta(uuid.uuid4(), cid, codigo) == "no_disponible"  # no es vendedor
    # Al final y sin volver a encender: el programa se despliega apagado y otros tests lo esperan así (como el del chat).
    otro = await _cliente_sin_chat(vendedor)
    await programa.fijar_activo(vendedor, encender=False, motivo="prueba", por="test")
    assert await _desde_alta(vendedor, otro, codigo) == "no_disponible"
    assert await _atribuciones(vendedor, otro) == []


async def test_ref18_los_mismos_limites_que_el_chat(vendedor, referidor) -> None:
    _, codigo = referidor
    cid = await _cliente_sin_chat(vendedor)
    for _ in range(5):
        assert await _desde_alta(vendedor, cid, _codigo()) == "invalido"
    assert await _desde_alta(vendedor, cid, codigo) == "limite"
    for _ in range(10):
        assert await _desde_alta(vendedor, await _cliente_sin_chat(vendedor), codigo) == "registrado"
    assert await _desde_alta(vendedor, await _cliente_sin_chat(vendedor), codigo) == "limite"


async def test_ref18_un_segundo_codigo_reemplaza_al_primero_y_pasa_a_descartada(vendedor, referidor) -> None:
    _, codigo = referidor
    otro = await _tenant("referidor-b-ref18")
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    segundo = _codigo()
    async with tenant_scope(otro):
        async with get_session() as session:
            await session.execute(
                text("insert into referral_codes (tenant_id, codigo) values (:t, :c)"), {"t": otro, "c": segundo}
            )
    cid = await _cliente_sin_chat(vendedor)
    assert await _desde_alta(vendedor, cid, codigo) == "registrado"
    assert await _desde_alta(vendedor, cid, segundo) == "registrado"
    assert [(f.codigo, f.estado) for f in await _atribuciones(vendedor, cid)] == [
        (codigo, "descartada"),
        (segundo, "vigente"),
    ]


async def test_ref18_aislamiento_la_atribucion_del_formulario_vive_en_el_vendedor(vendedor, referidor) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    _, codigo = referidor
    cid = await _cliente_sin_chat(vendedor)
    assert await _desde_alta(vendedor, cid, codigo) == "registrado"
    ajeno = await _tenant("ajeno-ref18")
    async with tenant_scope(ajeno):
        async with get_session() as session:
            assert (await session.execute(text("select count(*) from referral_attributions"))).scalar_one() == 0
    assert [f.estado for f in await _atribuciones(vendedor, cid)] == ["vigente"]


async def test_ref18_la_base_no_admite_un_chat_sin_conversacion(vendedor, referidor) -> None:
    from sqlalchemy.exc import IntegrityError

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    rid, codigo = referidor
    cid = await _cliente_sin_chat(vendedor)
    with pytest.raises(IntegrityError, match="ck_referral_attributions_conversacion"):
        async with tenant_scope(vendedor):
            async with get_session() as session:
                await session.execute(
                    text(
                        "insert into referral_attributions (tenant_id, customer_id, codigo, referidor_tenant_id, "
                        "estado, vence_en, origen) values (:t, :c, :k, :r, 'vigente', now() + interval '1 day', 'chat')"
                    ),
                    {"t": vendedor, "c": cid, "k": codigo, "r": rid},
                )


async def test_ref18_la_tool_sin_conversacion_sigue_siendo_invalida(vendedor, referidor) -> None:
    """La evidencia del chat no es opcional: sin conversación la tool no registra (invariante 7)."""
    from core.referrals.atribucion import registrar_atribucion

    _, codigo = referidor
    cid = await _cliente_sin_chat(vendedor)
    resultado = await registrar_atribucion(vendedor=vendedor, customer_id=cid, conversation_id=None, codigo=codigo)
    assert resultado == "invalido" and await _atribuciones(vendedor, cid) == []
