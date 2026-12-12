"""Pack inmobiliario, historial de precio y aviso de baja (HU-INMO-39) contra el stack real.

Criterios de aceptación de la HU:
- Historial: un trigger agrega una fila append-only por cada cambio de precio de un inmueble publicado.
- Alerta: una baja ≥ umbral avisa (por el outbox) a quien mostró interés, con alertas activas y consentimiento.
- Tope: quien ya recibió `alertas_max_por_semana` no recibe otro.
- Sin ruido: una subida o una corrección no avisan; dos bajas en 24 h dan un solo aviso.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

BOGOTA = ZoneInfo("America/Bogota")
EVENTO = "inmobiliario.precio_bajo"
HISTORIAL = "pack_inmobiliario_precio_historial"
INMUEBLES = "pack_inmobiliario_inmuebles"


def _dia_habil() -> datetime:
    """Un día hábil a las 11:00 de Bogotá, 3 días o más en el futuro: el historial (reloj real) ya cumplió su reposo."""
    from core.horario_contacto import en_horario_de_contacto

    momento = (datetime.now(BOGOTA) + timedelta(days=3)).replace(hour=11, minute=0, second=0, microsecond=0)
    while not en_horario_de_contacto(momento.astimezone(UTC), BOGOTA):
        momento += timedelta(days=1)
    return momento.astimezone(UTC)


AHORA = _dia_habil()


@pytest.fixture(autouse=True)
def _pack_cargado() -> None:
    from core.plugin_manager import plugin_manager

    if "pack_inmobiliario" not in {m.id for m in plugin_manager.list_modules()}:
        plugin_manager.scan()


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"pre-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Inmobiliaria {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _cliente(tid: uuid.UUID, consentimiento: tuple[str, ...] | None = ("otorgado",)) -> uuid.UUID:
    from core.db.models import Customer, CustomerConsent
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as s:
        c = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uuid.uuid4().hex}", name="Ana")
        s.add(c)
        await s.flush()
        for estado in consentimiento or ():
            s.add(CustomerConsent(tenant_id=tid, customer_id=c.id, estado=estado, origen="ficha"))
            await s.flush()
        return c.id


async def _perfil(tid: uuid.UUID, cliente: uuid.UUID, **kw: Any) -> None:
    from pack_inmobiliario.models import PerfilBusqueda

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    campos: dict[str, Any] = {
        "customer_id": cliente,
        "operacion": "arriendo",
        "tipos": ["apartamento"],
        "alertas_activas": True,
        "alertas_revisadas_at": AHORA,
        **kw,
    }
    async with tenant_scope(tid), get_session() as s:
        s.add(PerfilBusqueda(tenant_id=tid, **campos))


async def _inmueble(tid: uuid.UUID, **kw: Any) -> uuid.UUID:
    from pack_inmobiliario.models import Inmueble

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    campos: dict[str, Any] = {
        "codigo": f"P-{uuid.uuid4().hex[:8]}",
        "operacion": "arriendo",
        "tipo": "apartamento",
        "canon_mensual": Decimal("2000000"),
        "estado_comercial": "publicado",
        "ciudad": "Manizales",
        "titulo": "Apartamento luminoso",
        "direccion": "Calle 23 # 21-45 apto 502",
        "barrio_texto": "Cable",
        "publicado_at": AHORA - timedelta(days=10),
        **kw,
    }
    async with tenant_scope(tid), get_session() as s:
        i = Inmueble(tenant_id=tid, **campos)
        s.add(i)
        await s.flush()
        return i.id


async def _visita(tid: uuid.UUID, cliente: uuid.UUID, inmueble: uuid.UUID, estado: str = "realizada") -> None:
    from pack_inmobiliario.models import Visita

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as s:
        s.add(
            Visita(
                tenant_id=tid, inmueble_id=inmueble, customer_id=cliente, reserva_ref=uuid.uuid4().hex,
                inicio=AHORA - timedelta(days=5), fin=AHORA - timedelta(days=5) + timedelta(minutes=30), estado=estado,
            )
        )


async def _precio(tid: uuid.UUID, inmueble: uuid.UUID, canon: Any = None, venta: Any = None, por: uuid.UUID | None = None) -> None:
    """Cambia el precio como lo hace la aplicación: un UPDATE del inmueble."""
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    sets, args = ["actualizado_por = :por"], {"id": inmueble, "t": tid, "por": por}
    if canon is not None:
        sets.append("canon_mensual = :canon")
        args["canon"] = canon
    if venta is not None:
        sets.append("precio_venta = :venta")
        args["venta"] = venta
    async with tenant_scope(tid), get_session() as s:
        await s.execute(text(f"update {INMUEBLES} set {', '.join(sets)} where tenant_id = :t and id = :id"), args)


async def _historial(tid: uuid.UUID, inmueble: uuid.UUID) -> list[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as s:
        return list(
            (
                await s.execute(
                    text(f"select * from {HISTORIAL} where tenant_id = :t and inmueble_id = :i order by created_at, id"),
                    {"t": tid, "i": inmueble},
                )
            ).mappings()
        )


async def _avisar(tid: uuid.UUID, ahora: datetime = AHORA) -> int:
    from pack_inmobiliario import precio

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await precio.avisar_bajas(ahora)


async def _eventos(tid: uuid.UUID) -> list[Any]:
    from core.db.models import DomainEvent
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as s:
        return list((await s.execute(select(DomainEvent).where(DomainEvent.tenant_id == tid, DomainEvent.topic == EVENTO))).scalars())


async def _interesado(tid: uuid.UUID, inmueble: uuid.UUID, **kw: Any) -> uuid.UUID:
    """Un cliente con consentimiento, alertas activas (arriendo) y una visita realizada al inmueble."""
    cliente = await _cliente(tid, **kw)
    await _perfil(tid, cliente)
    await _visita(tid, cliente, inmueble)
    return cliente


# ------------------------------------------------------------------------------------------------ historial (trigger)
async def test_cada_cambio_de_precio_de_un_inmueble_publicado_deja_una_fila_con_quien_lo_cambio() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid, precio_venta=Decimal("300000000"))
    asesor = uuid.uuid4()
    await _precio(tid, inmueble, canon=Decimal("1800000"), venta=Decimal("290000000"), por=asesor)
    filas = await _historial(tid, inmueble)
    assert {(f["campo"], f["valor_anterior"], f["valor_nuevo"], f["cambiado_por"]) for f in filas} == {
        ("canon_mensual", Decimal("2000000.00"), Decimal("1800000.00"), asesor),
        ("precio_venta", Decimal("300000000.00"), Decimal("290000000.00"), asesor),
    }
    assert all(f["tenant_id"] == tid for f in filas)


async def test_sin_cambio_de_precio_o_sin_publicar_no_hay_historial() -> None:
    tid = await _negocio()
    publicado = await _inmueble(tid)
    borrador = await _inmueble(tid, estado_comercial="borrador")
    await _precio(tid, publicado, canon=Decimal("2000000"))  # mismo valor
    await _precio(tid, borrador, canon=Decimal("1000000"))
    assert await _historial(tid, publicado) == [] and await _historial(tid, borrador) == []


async def test_el_historial_es_append_only_y_el_runtime_solo_lo_lee() -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    inmueble = await _inmueble(tid)
    await _precio(tid, inmueble, canon=Decimal("1500000"))
    for sentencia in (
        f"update {HISTORIAL} set valor_nuevo = 1",
        f"delete from {HISTORIAL}",
        f"truncate {HISTORIAL}",
        f"insert into {HISTORIAL} (tenant_id, inmueble_id, campo, valor_anterior, valor_nuevo) "
        f"values (current_setting('app.tenant_id')::uuid, '{inmueble}', 'canon_mensual', 1, 2)",
    ):
        with pytest.raises(DBAPIError):
            async with tenant_scope(tid), get_session() as s:
                await s.execute(text(sentencia))
    assert len(await _historial(tid, inmueble)) == 1


async def test_el_historial_de_un_negocio_no_se_ve_desde_otro() -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    a, b = await _negocio(), await _negocio()
    inmueble = await _inmueble(a)
    await _precio(a, inmueble, canon=Decimal("1500000"))
    async with tenant_scope(b), get_session() as s:
        assert (await s.execute(text(f"select count(*) from {HISTORIAL}"))).scalar_one() == 0
    assert len(await _historial(a, inmueble)) == 1


# ------------------------------------------------------------------------------------------------ alerta, umbral y sin ruido
async def test_una_baja_sobre_el_umbral_avisa_a_quien_mostro_interes_sin_la_direccion() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    cliente = await _interesado(tid, inmueble)
    sin_interes = await _cliente(tid)
    await _perfil(tid, sin_interes)  # alertas activas pero sin interés en ESTE inmueble
    await _precio(tid, inmueble, canon=Decimal("1800000"))  # -10 %
    assert await _avisar(tid) == 1
    (evento,) = await _eventos(tid)
    p = evento.payload
    assert p["customer_id"] == str(cliente) and p["inmueble_id"] == str(inmueble)
    assert p["inmueble"] == {
        "titulo": "Apartamento luminoso", "barrio": "Cable", "precio_anterior": "$2.000.000", "precio": "$1.800.000"
    }
    assert "Calle 23" not in str(p)
    assert await _avisar(tid) == 0  # la marca avanzó: una segunda corrida no repite
    assert len(await _eventos(tid)) == 1


async def test_una_baja_bajo_el_umbral_no_avisa_y_el_umbral_es_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    from pack_inmobiliario import precio
    from pack_inmobiliario.config import InmobiliarioConfig

    tid = await _negocio()
    inmueble = await _inmueble(tid)
    await _interesado(tid, inmueble)
    await _precio(tid, inmueble, canon=Decimal("1940000"))  # -3 %
    assert await _avisar(tid) == 0 and await _eventos(tid) == []

    otro = await _inmueble(tid)
    await _interesado(tid, otro)
    await _precio(tid, otro, canon=Decimal("1940000"))

    async def con_umbral_2() -> InmobiliarioConfig:
        return InmobiliarioConfig(umbral_baja_precio_pct=2.0)

    monkeypatch.setattr(precio, "config_del_negocio", con_umbral_2)
    assert await _avisar(tid) == 1  # con 2 % la misma baja sí avisa


async def test_una_subida_o_una_correccion_no_avisan() -> None:
    tid = await _negocio()
    sube, corrige = await _inmueble(tid), await _inmueble(tid)
    await _interesado(tid, sube)
    await _interesado(tid, corrige)
    await _precio(tid, sube, canon=Decimal("2500000"))
    await _precio(tid, corrige, canon=Decimal("1000000"))  # se equivocó…
    await _precio(tid, corrige, canon=Decimal("2000000"))  # …y lo corrigió: neto cero
    assert len(await _historial(tid, corrige)) == 2
    assert await _avisar(tid) == 0 and await _eventos(tid) == []


async def test_dos_bajas_en_24_horas_dan_un_solo_aviso() -> None:
    tid = await _negocio()
    juntas, separadas = await _inmueble(tid), await _inmueble(tid)
    await _interesado(tid, juntas)
    await _interesado(tid, separadas)
    # Misma corrida: 2.000.000 → 1.900.000 → 1.700.000 se evalúa como UNA baja neta de 15 %.
    await _precio(tid, juntas, canon=Decimal("1900000"))
    await _precio(tid, juntas, canon=Decimal("1700000"))
    # Corridas distintas: el aviso ya salió y la segunda baja cae dentro de las 24 h siguientes.
    await _precio(tid, separadas, canon=Decimal("1800000"))
    assert await _avisar(tid) == 2
    await _precio(tid, separadas, canon=Decimal("1500000"))
    assert await _avisar(tid) == 0
    por_inmueble = sorted(e.payload["inmueble_id"] for e in await _eventos(tid))
    assert por_inmueble == sorted([str(juntas), str(separadas)])
    (neta,) = [e for e in await _eventos(tid) if e.payload["inmueble_id"] == str(juntas)]
    assert neta.payload["inmueble"]["precio_anterior"] == "$2.000.000" and neta.payload["inmueble"]["precio"] == "$1.700.000"


async def test_una_baja_pasadas_24_horas_del_ultimo_aviso_vuelve_a_avisar() -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    inmueble = await _inmueble(tid)
    await _interesado(tid, inmueble)
    await _precio(tid, inmueble, canon=Decimal("1800000"))
    assert await _avisar(tid) == 1
    async with tenant_scope(tid), get_session() as s:  # el aviso anterior fue hace 3 días
        await s.execute(
            text(f"update {INMUEBLES} set precio_bajo_avisado_at = now() - interval '3 days' where tenant_id = :t and id = :i"),
            {"t": tid, "i": inmueble},
        )
    await _precio(tid, inmueble, canon=Decimal("1600000"))
    assert await _avisar(tid) == 1  # otro cliente-evento distinto (otro cambio)
    assert len(await _eventos(tid)) == 2


async def test_un_cambio_reciente_espera_su_reposo(monkeypatch: pytest.MonkeyPatch) -> None:
    from pack_inmobiliario import precio

    async def siempre_en_horario(_: datetime) -> bool:
        return True

    monkeypatch.setattr(precio, "_en_horario", siempre_en_horario)
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    await _interesado(tid, inmueble)
    await _precio(tid, inmueble, canon=Decimal("1800000"))
    assert await _avisar(tid, datetime.now(UTC)) == 0  # recién cambiado: aún puede corregirse
    assert await _avisar(tid, datetime.now(UTC) + timedelta(hours=2)) == 1


async def test_destinatarios_por_oportunidad_visita_y_operacion() -> None:
    from pack_inmobiliario.models import Oportunidad

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    inmueble = await _inmueble(tid, operacion="venta_arriendo", precio_venta=Decimal("300000000"))
    por_oportunidad = await _cliente(tid)
    await _perfil(tid, por_oportunidad, operacion="venta")
    async with tenant_scope(tid), get_session() as s:
        s.add(Oportunidad(tenant_id=tid, customer_id=por_oportunidad, tipo="compra", etapa="contactado", inmueble_id=inmueble))
    visita_cancelada = await _cliente(tid)
    await _perfil(tid, visita_cancelada, operacion="venta")
    await _visita(tid, visita_cancelada, inmueble, estado="cancelada")
    de_arriendo = await _cliente(tid)
    await _perfil(tid, de_arriendo, operacion="arriendo")  # busca arriendo: la baja del precio de venta no le toca
    await _visita(tid, de_arriendo, inmueble)
    await _precio(tid, inmueble, venta=Decimal("270000000"))
    assert await _avisar(tid) == 1
    assert [e.payload["customer_id"] for e in await _eventos(tid)] == [str(por_oportunidad)]


# ------------------------------------------------------------------------------------------------ consentimiento, tope, horario
async def test_sin_consentimiento_no_se_emite() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    await _interesado(tid, inmueble, consentimiento=("otorgado", "revocado"))
    await _precio(tid, inmueble, canon=Decimal("1800000"))
    assert await _avisar(tid) == 0 and await _eventos(tid) == []


async def test_al_tope_semanal_no_se_emite(monkeypatch: pytest.MonkeyPatch) -> None:
    import core.marketing as marketing

    tid = await _negocio()
    inmueble = await _inmueble(tid)
    await _interesado(tid, inmueble)
    await _precio(tid, inmueble, canon=Decimal("1800000"))

    async def recibidas(*_: Any, **__: Any) -> int:
        return 2  # el tope por defecto de `alertas_max_por_semana`

    monkeypatch.setattr(marketing, "plantillas_de_marketing_recibidas", recibidas)
    assert await _avisar(tid) == 0 and await _eventos(tid) == []


async def test_fuera_del_horario_de_contacto_no_hace_nada_y_retoma() -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    inmueble = await _inmueble(tid)
    await _interesado(tid, inmueble)
    await _precio(tid, inmueble, canon=Decimal("1800000"))
    domingo = AHORA + timedelta(days=(6 - AHORA.astimezone(BOGOTA).weekday()) % 7 or 7)
    assert await _avisar(tid, domingo) == 0
    async with tenant_scope(tid), get_session() as s:
        marca = (await s.execute(text(f"select precio_bajo_revisado_at from {INMUEBLES} where id = :i"), {"i": inmueble})).scalar_one()
    assert marca is None  # no avanzó: el siguiente día hábil lo retoma
    assert await _avisar(tid) == 1


async def test_los_avisos_de_un_negocio_no_alcanzan_a_otro() -> None:
    a, b = await _negocio(), await _negocio()
    inmueble_a, inmueble_b = await _inmueble(a), await _inmueble(b)
    cliente_a, cliente_b = await _interesado(a, inmueble_a), await _interesado(b, inmueble_b)
    await _precio(a, inmueble_a, canon=Decimal("1800000"))
    await _precio(b, inmueble_b, canon=Decimal("1700000"))
    assert await _avisar(a) == 1 and await _avisar(b) == 1
    (ev_a,), (ev_b,) = await _eventos(a), await _eventos(b)
    assert (ev_a.tenant_id, ev_a.payload["customer_id"], ev_a.payload["inmueble_id"]) == (a, str(cliente_a), str(inmueble_a))
    assert (ev_b.tenant_id, ev_b.payload["customer_id"], ev_b.payload["inmueble_id"]) == (b, str(cliente_b), str(inmueble_b))


async def test_la_funcion_del_trigger_es_definer_con_search_path_fijo_y_sin_ejecucion_publica() -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(await _negocio()), get_session() as s:
        definer, config, publico = (
            await s.execute(
                text(
                    "select prosecdef, proconfig, has_function_privilege('app_runtime', oid, 'EXECUTE') "
                    "from pg_proc where proname = 'pack_inmobiliario_registrar_precio'"
                )
            )
        ).one()
    assert definer is True and config == ["search_path=pg_catalog, pg_temp"]
    assert publico is False
