"""Pack inmobiliario, visitas con el asesor del inmueble (HU-INMO-19) contra el stack real, sobre la agenda del core (ADR-0159).

Criterios de aceptación de la HU:
- Horarios reales: solo se ofrecen horarios libres de la agenda del asesor que lleva el inmueble.
- Confirmación: agendar deja una visita y una cita con `referencia`, y revela la dirección.
- Horario o inmueble no ofrecido: la acción lo rechaza.
- Solo sus visitas: reprogramar y cancelar solo consideran las visitas con el `customer_id` del cliente.
Más: idempotencia, choque con alternativas, aislamiento entre negocios y el cambio hecho por el asesor en la Agenda.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from typing import Any

import pytest
from _api_helpers import uniq
from sqlalchemy import select, text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

HORAS = '{"mon": "09:00-18:00", "tue": "09:00-18:00", "wed": "09:00-18:00", "thu": "09:00-18:00", "fri": "09:00-18:00", "sat": "09:00-18:00", "sun": "09:00-18:00"}'
DIRECCION = "Carrera 23 # 45-67 apto 502"


@pytest.fixture(autouse=True)
def _agenda_registrada():
    from pack_calendar.capability import PackCalendarScheduling

    from core.scheduling import scheduling_registry

    scheduling_registry.register("pack_calendar", PackCalendarScheduling())
    yield
    scheduling_registry.unregister("pack_calendar")


async def _negocio() -> uuid.UUID:
    from _api_helpers import ADMIN_EMAIL
    from _habilidades import onboard_tenant

    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    slug = uniq("visitas")
    tenant_id, _ = await onboard_tenant(
        name=f"Visitas {slug}",
        slug=slug,
        business_description="Inmobiliaria de prueba.",
        persona={"tone": "cercano"},
        packs=["pack_calendar"],
        admin_email=ADMIN_EMAIL,
    )
    async with tenant_scope(tenant_id):
        await plugin_manager.save_config(
            "pack_calendar",
            {
                "source": "interno",
                "business_hours": HORAS,
                "timezone": "America/Bogota",
                "slot_minutes": 60,
                "buffer_minutes": 0,
                "event_duration_minutes": 60,
            },
        )
    return tenant_id


async def _asesor(tenant_id: uuid.UUID, nombre: str = "Ana") -> uuid.UUID:
    from pack_calendar.models import Calendar

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    admin = uuid.uuid4()
    async with tenant_scope(tenant_id), get_session() as session:
        session.add(Calendar(tenant_id=tenant_id, name=nombre, responsable_admin_id=admin))
    return admin


async def _cliente(tenant_id: uuid.UUID) -> uuid.UUID:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id), get_session() as session:
        c = Customer(
            tenant_id=tenant_id,
            channel="whatsapp",
            external_id=f"wa-{uuid.uuid4().hex[:8]}",
            name="Cli",
        )
        session.add(c)
        await session.flush()
        return c.id


async def _inmueble(tenant_id: uuid.UUID, asesor: uuid.UUID | None, **campos: Any) -> uuid.UUID:
    from pack_inmobiliario.models import Inmueble

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    datos: dict[str, Any] = {
        "codigo": f"V-{uuid.uuid4().hex[:6]}",
        "titulo": "Apartamento Palermo",
        "operacion": "arriendo",
        "tipo": "apartamento",
        "canon_mensual": 1_850_000,
        "habitaciones": 3,
        "barrio_texto": "Palermo",
        "ciudad": "Manizales",
        "lat": 5.0689,
        "lng": -75.5174,
        "direccion": DIRECCION,
        "estado_comercial": "publicado",
        "asesor_admin_id": asesor,
    }
    async with tenant_scope(tenant_id), get_session() as session:
        i = Inmueble(**{**datos, **campos})
        session.add(i)
        await session.flush()
        return i.id


class _Cliente:
    """Una conversación de un cliente: sus llamadas comparten `conversation_id` y cada una trae su propia clave."""

    def __init__(self, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> None:
        self.tenant_id, self.customer_id, self.conversation_id = (
            tenant_id,
            customer_id,
            uuid.uuid4(),
        )

    def contexto(self, clave: str | None = None) -> Any:
        from core.mcp.types import ToolContext

        return ToolContext(
            conversation_id=self.conversation_id,
            customer_id=self.customer_id,
            idempotency_key=clave or uuid.uuid4().hex,
            channel="test",
        )

    async def mostrar(self, *ids: uuid.UUID) -> None:
        """Lo que escribe la búsqueda (HU-INMO-14): los ids mostrados, en el orden de la lista."""
        from pack_inmobiliario.suprimir import clave_redis

        from core.memory.working import get_redis

        await get_redis().set(
            clave_redis(self.tenant_id, self.conversation_id, "inmuebles_mostrados"),
            json.dumps([str(i) for i in ids]),
            ex=600,
        )

    async def llamar(
        self, nombre: str, argumentos: dict[str, Any], clave: str | None = None
    ) -> dict[str, Any]:
        from pack_inmobiliario import skills_visitas

        from core.shared.tenant import tenant_scope

        async with tenant_scope(self.tenant_id):
            return await getattr(skills_visitas, nombre)(argumentos, self.contexto(clave))


async def _filas(tenant_id: uuid.UUID) -> list[Any]:
    from pack_inmobiliario.models import Visita

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id), get_session() as session:
        return list((await session.execute(select(Visita).order_by(Visita.created_at))).scalars())


async def _citas(tenant_id: uuid.UUID) -> list[Any]:
    from pack_calendar.models import Appointment

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id), get_session() as session:
        return list((await session.execute(select(Appointment))).scalars())


async def _escenario() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, _Cliente]:
    tid = await _negocio()
    asesor = await _asesor(tid)
    inmueble = await _inmueble(tid, asesor)
    cliente = _Cliente(tid, await _cliente(tid))
    await cliente.mostrar(inmueble)
    return tid, asesor, inmueble, cliente


# ------------------------------------------------------------------------------------------------ horarios reales
async def test_solo_se_ofrecen_horarios_libres_del_asesor_del_inmueble() -> None:
    from core.scheduling import scheduling_registry
    from core.shared.tenant import tenant_scope

    tid, asesor, _, cliente = await _escenario()
    primero = await cliente.llamar("disponibilidad", {"indice": 1})
    assert primero["estado"] == "ok" and primero["horarios"]
    ocupado = datetime.fromisoformat(
        next(iter(json.loads(await _redis_get(tid, cliente.conversation_id)).values()))[0]
    )
    otro = _Cliente(tid, await _cliente(tid))
    async with tenant_scope(tid):
        agenda = await scheduling_registry.para(solicitante="pack_cobranza")
        assert agenda is not None
        reservada = await agenda.reservar(
            customer_id=otro.customer_id,
            admin_id=asesor,
            inicio=ocupado,
            duracion=45,
            titulo="Otra cita",
            ref_local="x:1",
            idempotency_key="k-x",
        )
    assert reservada["estado"] == "reservada"
    segundo = await cliente.llamar("disponibilidad", {"indice": 1})
    etiquetas = [h["etiqueta"] for h in segundo["horarios"]]
    from pack_inmobiliario.visitas import etiqueta

    assert etiqueta(ocupado) not in etiquetas  # la hora que otra cita ocupó ya no se ofrece
    assert len(etiquetas) <= 8


async def _redis_get(tid: uuid.UUID, conversacion: uuid.UUID) -> str:
    from pack_inmobiliario.suprimir import clave_redis

    from core.memory.working import get_redis

    return await get_redis().get(clave_redis(tid, conversacion, "visita_horarios"))


async def test_sin_equipo_registrado_la_visita_va_a_la_agenda_principal() -> None:
    """Un negocio de una sola persona no registra asesores: se agenda en la agenda principal, sin responsable."""
    from pack_inmobiliario.models import Visita
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    inmueble = await _inmueble(tid, None)
    cliente = _Cliente(tid, await _cliente(tid))
    await cliente.mostrar(inmueble)
    r = await cliente.llamar("disponibilidad", {"indice": 1})
    assert r.get("horarios"), r
    r = await cliente.llamar("agendar", {"indice": 1, "horario": 1})
    assert "error" not in r, r
    async with tenant_scope(tid), get_session() as session:
        visita = (await session.execute(select(Visita).where(Visita.tenant_id == tid))).scalar_one()
    assert visita.asesor_admin_id is None and visita.reserva_id is not None


async def test_con_equipo_un_inmueble_sin_asesor_no_ofrece_horarios() -> None:
    from pack_inmobiliario.models import Asesor

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    admin = await _asesor(tid)
    async with tenant_scope(tid), get_session() as session:
        session.add(Asesor(tenant_id=tid, admin_id=admin, operaciones=["arriendo"]))
    inmueble = await _inmueble(tid, None)
    cliente = _Cliente(tid, await _cliente(tid))
    await cliente.mostrar(inmueble)
    r = await cliente.llamar("disponibilidad", {"indice": 1})
    assert r["estado"] == "sin_asesor" and "error" in r and "horarios" not in r


async def test_asesor_sin_agenda_no_inventa_horarios() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid, uuid.uuid4())  # el asesor del inmueble no tiene agenda
    cliente = _Cliente(tid, await _cliente(tid))
    await cliente.mostrar(inmueble)
    r = await cliente.llamar("disponibilidad", {"indice": 1})
    assert r["estado"] == "sin_agenda_del_asesor" and "horarios" not in r


# ------------------------------------------------------------------------------------------------ confirmación
async def test_agendar_deja_visita_y_cita_con_referencia_y_revela_la_direccion() -> None:
    from pack_inmobiliario import ficha

    from core.shared.tenant import tenant_scope

    tid, asesor, inmueble, cliente = await _escenario()
    r0 = await cliente.llamar("disponibilidad", {"indice": 1})
    r = await cliente.llamar("agendar", {"indice": 1, "horario": 2})
    assert r["estado"] == "agendada" and r["direccion_revelada"] is True
    assert DIRECCION in r["_safe_append"] and "quedó para el" in r["_safe_append"]
    assert r0["horarios"][1]["etiqueta"] == r["cuando"]
    visitas, citas = await _filas(tid), await _citas(tid)
    assert len(visitas) == 1 and len(citas) == 1
    v, c = visitas[0], citas[0]
    assert (
        v.estado == "agendada"
        and v.customer_id == cliente.customer_id
        and v.inmueble_id == inmueble
    )
    assert v.asesor_admin_id == asesor and c.asignado_admin_id == asesor
    assert c.referencia == f"pack_inmobiliario:{v.reserva_ref}" and v.reserva_id == c.id
    assert v.direccion_revelada_at is not None
    # La dirección se reveló: la ficha ya la entrega a ESTE cliente, y a otro cliente del negocio no.
    async with tenant_scope(tid):
        assert await ficha.tiene_visita_confirmada(cliente.customer_id, inmueble) is True
        assert await ficha.tiene_visita_confirmada(await _cliente_scope(tid), inmueble) is False


async def _cliente_scope(tid: uuid.UUID) -> uuid.UUID:
    return await _cliente(tid)


async def test_la_auditoria_no_guarda_la_direccion() -> None:
    from pack_inmobiliario import skills_visitas

    _, _, _, cliente = await _escenario()
    await cliente.llamar("disponibilidad", {"indice": 1})
    r = await cliente.llamar("agendar", {"indice": 1, "horario": 1})
    guardado = next(
        t for t in skills_visitas.VisitasSkill().get_tools() if t.name == "inmo_agendar_visita"
    ).resumen_de_auditoria(r)
    assert DIRECCION not in json.dumps(guardado, default=str)


async def test_repetir_la_llamada_no_duplica_la_visita() -> None:
    tid, _, _, cliente = await _escenario()
    await cliente.llamar("disponibilidad", {"indice": 1})
    a = await cliente.llamar("agendar", {"indice": 1, "horario": 1}, clave="reintento-1")
    b = await cliente.llamar("agendar", {"indice": 1, "horario": 1}, clave="reintento-1")
    assert a["estado"] == b["estado"] == "agendada" and a["visita"] == b["visita"]
    assert len(await _filas(tid)) == 1 and len(await _citas(tid)) == 1
    # Otra llamada (otra clave) al mismo inmueble no abre una segunda visita viva.
    c = await cliente.llamar("agendar", {"indice": 1, "horario": 3})
    assert c["estado"] == "ya_tiene_visita"
    assert len(await _filas(tid)) == 1


# ------------------------------------------------------------------------------------------------ horario o inmueble no ofrecido
async def test_horario_no_ofrecido_se_rechaza() -> None:
    tid, _, _, cliente = await _escenario()
    sin_oferta = await cliente.llamar("agendar", {"indice": 1, "horario": 1})
    assert sin_oferta["estado"] == "horario_no_ofrecido" and "error" in sin_oferta
    await cliente.llamar("disponibilidad", {"indice": 1})
    for malo in (0, 99, -1, "10:00", None, True):
        r = await cliente.llamar("agendar", {"indice": 1, "horario": malo})
        assert r["estado"] == "horario_no_ofrecido", malo
    assert await _filas(tid) == [] and await _citas(tid) == []


async def test_inmueble_no_mostrado_se_rechaza_aunque_haya_horarios_de_otro() -> None:
    tid, asesor, _, cliente = await _escenario()
    otro = await _inmueble(
        tid, asesor
    )  # existe y es publicado, pero no se le mostró a este cliente
    await cliente.llamar("disponibilidad", {"indice": 1})
    r = await cliente.llamar("agendar", {"indice": 2, "horario": 1})
    assert r["estado"] == "indice_no_mostrado"
    r = await cliente.llamar("disponibilidad", {"indice": 2})
    assert r["estado"] == "indice_no_mostrado"
    # Los horarios que se ofrecieron para un inmueble no sirven para otro que sí se mostró.
    await cliente.mostrar(await _primero(tid), otro)
    r = await cliente.llamar("agendar", {"indice": 2, "horario": 1})
    assert r["estado"] == "horario_no_ofrecido"
    assert await _filas(tid) == [] and await _citas(tid) == []


async def _primero(tid: uuid.UUID) -> uuid.UUID:
    from pack_inmobiliario.models import Inmueble

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        return (
            await session.execute(select(Inmueble.id).order_by(Inmueble.created_at).limit(1))
        ).scalar_one()


async def test_inmueble_despublicado_no_se_agenda() -> None:
    from pack_inmobiliario.models import Inmueble

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, _, inmueble, cliente = await _escenario()
    await cliente.llamar("disponibilidad", {"indice": 1})
    async with tenant_scope(tid), get_session() as session:
        fila = (await session.execute(select(Inmueble).where(Inmueble.id == inmueble))).scalar_one()
        fila.estado_comercial = "arrendado"
    r = await cliente.llamar("agendar", {"indice": 1, "horario": 1})
    assert r["estado"] == "no_disponible" and await _citas(tid) == []


# ------------------------------------------------------------------------------------------------ choque
async def test_choque_entre_la_oferta_y_la_confirmacion_ofrece_alternativas() -> None:
    tid, _, inmueble, cliente = await _escenario()
    otro = _Cliente(tid, await _cliente(tid))
    await otro.mostrar(inmueble)
    await cliente.llamar("disponibilidad", {"indice": 1})
    await otro.llamar("disponibilidad", {"indice": 1})
    primero = await otro.llamar("agendar", {"indice": 1, "horario": 1})
    assert primero["estado"] == "agendada"
    r = await cliente.llamar(
        "agendar", {"indice": 1, "horario": 1}
    )  # la misma hora que acaba de tomar el otro
    assert r["estado"] == "choque" and r["horarios"] and "error" in r
    assert primero["cuando"] not in [h["etiqueta"] for h in r["horarios"]]
    assert len(await _filas(tid)) == 1
    # Lo ofrecido ahora son las alternativas: el cliente elige una de ellas y queda agendada.
    ok = await cliente.llamar("agendar", {"indice": 1, "horario": 1})
    assert ok["estado"] == "agendada" and len(await _filas(tid)) == 2


# ------------------------------------------------------------------------------------------------ solo sus visitas
async def test_reprogramar_y_cancelar_solo_las_visitas_del_cliente() -> None:
    tid, _, inmueble, cliente = await _escenario()
    ajeno = _Cliente(tid, await _cliente(tid))
    await ajeno.mostrar(inmueble)
    await cliente.llamar("disponibilidad", {"indice": 1})
    propia = await cliente.llamar("agendar", {"indice": 1, "horario": 1})
    assert propia["estado"] == "agendada"

    # Otro cliente del mismo negocio no ve esa visita: ni para mover ni para cancelar.
    assert (await ajeno.llamar("cancelar", {}))["estado"] == "sin_visitas"
    assert (await ajeno.llamar("cancelar", {"visita": 1}))["estado"] == "sin_visitas"
    assert (await ajeno.llamar("disponibilidad", {"visita": 1}))["estado"] == "sin_visitas"
    assert (await ajeno.llamar("reprogramar", {"visita": 1, "horario": 1}))[
        "estado"
    ] == "sin_visitas"
    assert (await _filas(tid))[0].estado == "agendada"

    # El dueño la mueve a otro horario ofrecido.
    ofrecidos = await cliente.llamar("disponibilidad", {"visita": 1})
    assert ofrecidos["estado"] == "ok"
    movida = await cliente.llamar("reprogramar", {"horario": 3})
    assert (
        movida["estado"] == "reprogramada"
        and movida["cuando"] == ofrecidos["horarios"][2]["etiqueta"]
    )
    fila = (await _filas(tid))[0]
    assert fila.estado == "reprogramada" and len(await _citas(tid)) == 1
    # Un horario que no se ofreció para esa visita no la mueve.
    assert (await cliente.llamar("reprogramar", {"horario": 99}))["estado"] == "horario_no_ofrecido"

    cancelada = await cliente.llamar("cancelar", {})
    assert cancelada["estado"] == "cancelada"
    assert (await _filas(tid))[0].estado == "cancelada"
    assert [c.status for c in await _citas(tid)] == ["cancelled"]
    assert (await cliente.llamar("cancelar", {}))["estado"] == "sin_visitas"
    # Cancelada la visita, el horario vuelve a estar libre y puede agendar otra.
    nueva = await cliente.llamar("disponibilidad", {"indice": 1})
    assert nueva["estado"] == "ok"
    assert (await cliente.llamar("agendar", {"indice": 1, "horario": 1}))["estado"] == "agendada"


async def test_la_pregunta_del_agente_se_compara_con_el_estado_del_servidor() -> None:
    """Adenda 2026-12-22 de ADR-0050: agendar y mover se reconocen solo con el horario y la visita reales."""
    from pack_inmobiliario import pregunta_visita as p

    from core.shared.tenant import tenant_scope

    tid, _, inmueble, cliente = await _escenario()
    ajeno = _Cliente(tid, await _cliente(tid))
    await ajeno.mostrar(inmueble)

    async def reconoce(fn: Any, args: dict[str, Any], texto: str, quien: _Cliente = cliente) -> bool:
        async with tenant_scope(tid):
            return await fn(args, quien.contexto(), texto)

    r = await cliente.llamar("disponibilidad", {"indice": 1})
    uno = r["horarios"][0]["etiqueta"]
    agendo = f"Sería el {uno}. ¿Confirmas la visita al apartamento 1?"
    assert await reconoce(p.por_agendar, {"indice": 1, "horario": 1}, agendo)
    assert not await reconoce(p.por_agendar, {"indice": 1, "horario": 2}, agendo)
    assert not await reconoce(p.por_agendar, {"indice": 2, "horario": 1}, agendo)
    assert not await reconoce(p.por_agendar, {"indice": 1, "horario": 1}, agendo, ajeno)  # a él no se le ofreció

    assert (await cliente.llamar("agendar", {"indice": 1, "horario": 1}))["estado"] == "agendada"
    libres = (await cliente.llamar("disponibilidad", {"visita": 1}))["horarios"]
    nuevo = libres[2]["etiqueta"]
    muevo = f"Paso tu visita del {uno} al {nuevo}. ¿Confirmas el cambio?"
    assert await reconoce(p.por_reprogramar, {"horario": 3}, muevo)
    assert not await reconoce(p.por_reprogramar, {"horario": 1}, muevo)


async def test_con_varias_visitas_pide_cual() -> None:
    tid, asesor, inmueble, cliente = await _escenario()
    otro = await _inmueble(tid, asesor, titulo="Casa Chipre")
    await cliente.mostrar(inmueble, otro)
    for n in (1, 2):
        await cliente.llamar("disponibilidad", {"indice": n})
        assert (await cliente.llamar("agendar", {"indice": n, "horario": n}))[
            "estado"
        ] == "agendada"
    r = await cliente.llamar("cancelar", {})
    assert r["estado"] == "elegir_visita" and len(r["visitas"]) == 2
    assert (await cliente.llamar("cancelar", {"visita": 2}))["estado"] == "cancelada"
    assert [v.estado for v in await _filas(tid)].count("cancelada") == 1


# ------------------------------------------------------------------------------------------------ cambios hechos en la Agenda
async def test_si_el_asesor_cancela_la_cita_en_la_agenda_la_visita_lo_sigue() -> None:
    from pack_calendar.models import Appointment
    from pack_inmobiliario import visitas

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, _, _, cliente = await _escenario()
    await cliente.llamar("disponibilidad", {"indice": 1})
    await cliente.llamar("agendar", {"indice": 1, "horario": 1})
    visita = (await _filas(tid))[0]
    referencia = f"pack_inmobiliario:{visita.reserva_ref}"
    async with tenant_scope(tid):
        # Una cita de otro pack con otra referencia no toca la visita.
        await visitas.al_cambiar_cita(
            appointment_id=str(uuid.uuid4()),
            accion="cancelada",
            referencia="pack_cobranza:x",
            inicio=None,
        )
        assert (await _filas_en_scope())[0].estado == "agendada"
        nuevo = visita.inicio.replace(hour=visita.inicio.hour + 1)
        await visitas.al_cambiar_cita(
            appointment_id=str(visita.reserva_id),
            accion="reprogramada",
            referencia=referencia,
            inicio=nuevo.isoformat(),
        )
        movida = (await _filas_en_scope())[0]
        assert (
            movida.estado == "reprogramada"
            and movida.inicio == nuevo
            and movida.fin - movida.inicio == visita.fin - visita.inicio
        )
        await visitas.al_cambiar_cita(
            appointment_id=str(visita.reserva_id),
            accion="cancelada",
            referencia=referencia,
            inicio=None,
        )
        assert (await _filas_en_scope())[0].estado == "cancelada"
        async with get_session() as session:
            eventos = (
                (
                    await session.execute(
                        text(
                            "select topic from domain_events where tenant_id = :t and topic like 'inmobiliario.visita_%' order by created_at"
                        ),
                        {"t": tid},
                    )
                )
                .scalars()
                .all()
            )
    assert sorted(eventos) == [
        "inmobiliario.visita_agendada",
        "inmobiliario.visita_cancelada",
        "inmobiliario.visita_reprogramada",
    ]
    assert (
        Appointment
    )  # la cita del asesor sigue siendo de pack-calendar: aquí solo se cruza por la referencia


async def _filas_en_scope() -> list[Any]:
    from pack_inmobiliario.models import Visita

    from core.db.session import get_session

    async with get_session() as session:
        return list((await session.execute(select(Visita))).scalars())


# ------------------------------------------------------------------------------------------------ aislamiento
async def test_las_visitas_de_un_negocio_no_se_ven_desde_otro() -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    _, _, inmueble, cliente = await _escenario()
    await cliente.llamar("disponibilidad", {"indice": 1})
    await cliente.llamar("agendar", {"indice": 1, "horario": 1})
    otro = await _negocio()
    assert await _filas(otro) == []
    async with tenant_scope(otro), get_session() as session:
        assert (
            await session.execute(text("select count(*) from pack_inmobiliario_visitas"))
        ).scalar_one() == 0
        assert (
            await session.execute(
                text("select count(*) from pack_inmobiliario_visitas where inmueble_id = :i"),
                {"i": inmueble},
            )
        ).scalar_one() == 0
    # Y el cliente del otro negocio tampoco puede usar el inmueble de este.
    ajeno = _Cliente(otro, await _cliente(otro))
    await ajeno.mostrar(inmueble)
    assert (await ajeno.llamar("disponibilidad", {"indice": 1}))["estado"] == "no_disponible"
