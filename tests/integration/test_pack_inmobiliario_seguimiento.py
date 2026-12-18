"""Pack inmobiliario, seguimiento post-visita y encuesta (HU-INMO-21) contra el stack real.

Criterios de aceptación de la HU:
- Encuesta: una visita marcada como realizada recibe su encuesta (aviso declarado) cuando pasan `horas_encuesta_post_visita`.
- Interés: «me interesa» queda en la visita y en la oportunidad, y el asesor recibe aviso.
- No asistió: se ofrece reprogramar una sola vez.
Más: idempotencia del cron, aislamiento por cliente y por negocio.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from test_pack_inmobiliario_visitas import (
    _Cliente,
    _cliente,
    _escenario,
    _filas,
)

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


@pytest.fixture(autouse=True)
def _agenda_registrada():
    from pack_calendar.capability import PackCalendarScheduling

    from core.scheduling import scheduling_registry

    scheduling_registry.register("pack_calendar", PackCalendarScheduling())
    yield
    scheduling_registry.unregister("pack_calendar")


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    from core.tasks import push_tasks

    enviados: list[Any] = []
    monkeypatch.setattr(push_tasks.send_push_batch, "delay", lambda *a, **k: enviados.append(a))
    return enviados


async def _visita_agendada(cliente: _Cliente, horario: int = 1, indice: int = 1) -> Any:
    await cliente.llamar("disponibilidad", {"indice": indice})
    r = await cliente.llamar("agendar", {"indice": indice, "horario": horario})
    assert r["estado"] == "agendada", r
    return next(v for v in await _filas(cliente.tenant_id) if str(v.id) == r["visita"])


async def _asistio(tid: uuid.UUID, visita: Any, asistio: bool = True) -> None:
    from pack_inmobiliario import seguimiento

    from core.shared.tenant import tenant_scope

    manejador = seguimiento.al_asistir if asistio else seguimiento.al_no_asistir
    async with tenant_scope(tid):
        await manejador(appointment_id=str(visita.reserva_id), customer_id=str(visita.customer_id))


async def _visita(tid: uuid.UUID, visita_id: uuid.UUID) -> Any:
    return next(v for v in await _filas(tid) if v.id == visita_id)


async def _eventos(tid: uuid.UUID, topic: str) -> list[Any]:
    from core.db.models import DomainEvent
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        return list(
            (
                await session.execute(
                    select(DomainEvent).where(DomainEvent.tenant_id == tid, DomainEvent.topic == topic)
                )
            ).scalars()
        )


async def _enviar(tid: uuid.UUID, ahora: datetime | None = None) -> int:
    from pack_inmobiliario import seguimiento

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await seguimiento.enviar_encuestas(ahora)


# ------------------------------------------------------------------------------------------------ asistencia
async def test_la_agenda_marca_la_visita_realizada_y_emite_su_evento() -> None:
    tid, _, _, cliente = await _escenario()
    visita = await _visita_agendada(cliente)
    await _asistio(tid, visita)
    v = await _visita(tid, visita.id)
    assert v.estado == "realizada" and v.resultado_at is not None and v.encuesta_enviada_at is None
    assert len(await _eventos(tid, "inmobiliario.visita_realizada")) == 1
    await _asistio(tid, visita)  # la Agenda reentrega: no cambia nada ni duplica el evento
    assert len(await _eventos(tid, "inmobiliario.visita_realizada")) == 1


async def test_una_cita_de_otro_negocio_o_sin_visita_no_toca_nada() -> None:
    from pack_inmobiliario import seguimiento

    from core.shared.tenant import tenant_scope

    tid, _, _, cliente = await _escenario()
    visita = await _visita_agendada(cliente)
    otro, _, _, _ = await _escenario()
    async with tenant_scope(otro):  # la RLS del otro negocio no ve la visita
        await seguimiento.al_asistir(appointment_id=str(visita.reserva_id), customer_id=str(visita.customer_id))
    async with tenant_scope(tid):
        await seguimiento.al_asistir(appointment_id=str(uuid.uuid4()), customer_id=str(uuid.uuid4()))
        await seguimiento.al_asistir(appointment_id="no-es-un-uuid")
    assert (await _visita(tid, visita.id)).estado == "agendada"


# ------------------------------------------------------------------------------------------------ encuesta
async def test_la_encuesta_sale_a_las_dos_horas_y_una_sola_vez() -> None:
    tid, _, _, cliente = await _escenario()
    visita = await _visita_agendada(cliente)
    await _asistio(tid, visita)
    ahora = datetime.now(UTC)
    assert await _enviar(tid, ahora + timedelta(minutes=119)) == 0  # aún no pasan las 2 horas
    assert await _enviar(tid, ahora + timedelta(hours=2, minutes=1)) == 1
    eventos = await _eventos(tid, "inmobiliario.visita_encuesta")
    assert len(eventos) == 1
    payload = eventos[0].payload
    assert payload["customer_id"] == str(cliente.customer_id) and payload["visita_id"] == str(visita.id)
    assert payload["inmueble"] == {"titulo": "Apartamento Palermo"}
    assert "Carrera" not in str(payload)  # nunca la dirección exacta
    assert (await _visita(tid, visita.id)).encuesta_enviada_at is not None
    assert await _enviar(tid, ahora + timedelta(hours=5)) == 0  # el cron no la reemite


async def test_visita_no_realizada_o_sin_cliente_no_recibe_encuesta() -> None:
    tid, _, _, cliente = await _escenario()
    agendada = await _visita_agendada(cliente)
    futuro = datetime.now(UTC) + timedelta(days=3)
    assert await _enviar(tid, futuro) == 0  # agendada: no hay encuesta
    await _asistio(tid, agendada, asistio=False)
    assert await _enviar(tid, futuro) == 0  # no asistió: tampoco
    assert await _eventos(tid, "inmobiliario.visita_encuesta") == []


async def test_la_espera_es_la_que_configura_el_negocio() -> None:
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    tid, _, _, cliente = await _escenario()
    # La FK de plugin_configs pide la fila en `plugins`: no depender de que otro test la haya creado.
    await plugin_manager.sync_registry()
    async with tenant_scope(tid):
        await plugin_manager.save_config("pack_inmobiliario", {"horas_encuesta_post_visita": 6})
    visita = await _visita_agendada(cliente)
    await _asistio(tid, visita)
    ahora = datetime.now(UTC)
    assert await _enviar(tid, ahora + timedelta(hours=3)) == 0
    assert await _enviar(tid, ahora + timedelta(hours=6, minutes=1)) == 1


async def test_el_cron_recorre_los_negocios_y_el_aviso_declarado_valida() -> None:
    from pack_inmobiliario import seguimiento
    from pack_inmobiliario.module import AVISOS, AvisoVisitaEncuesta

    from core.gateway.aviso_registry import AvisoDeclarado

    aviso = next(a for a in AVISOS if a.evento == "inmobiliario.visita_encuesta")
    assert isinstance(aviso, AvisoDeclarado) and aviso.esquema is AvisoVisitaEncuesta
    AvisoVisitaEncuesta.model_validate(
        {"customer_id": str(uuid.uuid4()), "visita_id": str(uuid.uuid4()), "inmueble": {"titulo": "x"}}
    )
    assert await seguimiento.enviar_encuestas_todos() >= 0


# ------------------------------------------------------------------------------------------------ respuesta
async def _con_encuesta(cliente: _Cliente) -> Any:
    visita = await _visita_agendada(cliente)
    await _asistio(cliente.tenant_id, visita)
    assert await _enviar(cliente.tenant_id, datetime.now(UTC) + timedelta(hours=3)) == 1
    return visita


async def test_me_interesa_guarda_la_respuesta_deja_nota_y_avisa_al_asesor(pushes: list[Any]) -> None:
    from pack_inmobiliario import oportunidades

    from core.shared.tenant import tenant_scope

    tid, asesor, _, cliente = await _escenario()
    visita = await _con_encuesta(cliente)
    r = await cliente.llamar("encuesta", {"calificacion": 5, "interesa": True})
    assert r["estado"] == "registrada" and "te interesa" in r["_safe_append"]
    v = await _visita(tid, visita.id)
    assert v.calificacion == 5 and v.interes_post == "me_interesa"
    assert v.oportunidad_id is not None
    async with tenant_scope(tid):
        notas = [e for e in await oportunidades.eventos_de(v.oportunidad_id) if e.tipo == "nota"]
    assert len(notas) == 1 and notas[0].detalle["interes"] == "me_interesa"
    assert len(pushes) == 1
    assert pushes[0][1] == [str(asesor)]  # al asesor del inmueble, que lleva la oportunidad


async def test_responder_dos_veces_no_cambia_ni_duplica(pushes: list[Any]) -> None:
    tid, _, _, cliente = await _escenario()
    visita = await _con_encuesta(cliente)
    await cliente.llamar("encuesta", {"calificacion": 4, "interesa": True})
    await cliente.llamar("encuesta", {"calificacion": 1, "interesa": False})
    v = await _visita(tid, visita.id)
    assert v.calificacion == 4 and v.interes_post == "me_interesa"  # la primera respuesta es la que vale
    assert len(pushes) == 1


async def test_solo_la_calificacion_y_despues_el_interes(pushes: list[Any]) -> None:
    tid, _, _, cliente = await _escenario()
    visita = await _con_encuesta(cliente)
    r = await cliente.llamar("encuesta", {"calificacion": 3})
    assert r["estado"] == "registrada" and "te interesa" not in r["_safe_append"]
    assert (await _visita(tid, visita.id)).interes_post is None and pushes == []
    await cliente.llamar("encuesta", {"interesa": False})
    v = await _visita(tid, visita.id)
    assert v.calificacion == 3 and v.interes_post == "no_me_interesa"
    assert pushes == []  # solo se avisa al asesor cuando le interesa


@pytest.mark.parametrize("argumentos", [{}, {"calificacion": 0}, {"calificacion": 6}, {"calificacion": "x"}, {"interesa": "si"}])
async def test_una_respuesta_inventada_o_vacia_se_rechaza(argumentos: dict[str, Any]) -> None:
    tid, _, _, cliente = await _escenario()
    visita = await _con_encuesta(cliente)
    r = await cliente.llamar("encuesta", argumentos)
    assert r["estado"] == "rechazada" and r["error"] == "sin_respuesta"
    v = await _visita(tid, visita.id)
    assert v.calificacion is None and v.interes_post is None


async def test_sin_encuesta_enviada_no_hay_nada_que_responder() -> None:
    tid, _, _, cliente = await _escenario()
    visita = await _visita_agendada(cliente)
    await _asistio(tid, visita)  # realizada, pero la encuesta aún no sale
    r = await cliente.llamar("encuesta", {"calificacion": 5, "interesa": True})
    assert r["error"] == "sin_encuesta"
    assert (await _visita(tid, visita.id)).calificacion is None


async def test_la_respuesta_solo_toca_las_visitas_del_propio_cliente() -> None:
    tid, _, _, cliente = await _escenario()
    visita = await _con_encuesta(cliente)
    otro = _Cliente(tid, await _cliente(tid))
    r = await otro.llamar("encuesta", {"calificacion": 1, "interesa": False})
    assert r["error"] == "sin_encuesta"
    v = await _visita(tid, visita.id)
    assert v.calificacion is None and v.interes_post is None


async def test_una_encuesta_vieja_ya_no_se_puede_responder() -> None:
    from pack_inmobiliario.models import Visita

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, _, _, cliente = await _escenario()
    visita = await _con_encuesta(cliente)
    async with tenant_scope(tid), get_session() as session:
        fila = (await session.execute(select(Visita).where(Visita.id == visita.id))).scalar_one()
        fila.encuesta_enviada_at = datetime.now(UTC) - timedelta(days=30)
    r = await cliente.llamar("encuesta", {"calificacion": 5})
    assert r["error"] == "sin_encuesta"


# ------------------------------------------------------------------------------------------------ no asistió
async def test_no_asistio_ofrece_reprogramar_una_sola_vez(pushes: list[Any]) -> None:
    tid, _, inmueble, cliente = await _escenario()
    primera = await _visita_agendada(cliente)
    await _asistio(tid, primera, asistio=False)
    v = await _visita(tid, primera.id)
    assert v.estado == "no_asistio" and v.reprogramacion_ofrecida_at is not None
    assert len(await _eventos(tid, "inmobiliario.visita_no_asistida")) == 1

    # El cliente acepta: el inmueble sale del servidor (`perdida`), no de la lista mostrada ni de un id.
    await cliente.mostrar()  # la conversación no tiene lista de inmuebles
    d = await cliente.llamar("disponibilidad", {"perdida": True})
    assert d["estado"] == "ok" and d["horarios"]
    nueva = await cliente.llamar("agendar", {"perdida": True, "horario": 1})
    assert nueva["estado"] == "agendada"
    filas = await _filas(tid)
    assert len(filas) == 2 and {f.estado for f in filas} == {"no_asistio", "agendada"}
    assert all(f.inmueble_id == inmueble for f in filas)

    # Ya la usó: no se vuelve a ofrecer por esa vía.
    again = await cliente.llamar("disponibilidad", {"perdida": True})
    assert again["error"] == "reprogramacion_usada"

    # Falta otra vez: la segunda falta al mismo inmueble ya no abre otra reprogramación.
    segunda = next(f for f in filas if f.estado == "agendada")
    await _asistio(tid, segunda, asistio=False)
    v2 = await _visita(tid, segunda.id)
    assert v2.estado == "no_asistio" and v2.reprogramacion_ofrecida_at is None
    assert (await cliente.llamar("disponibilidad", {"perdida": True}))["error"] == "reprogramacion_usada"


async def test_perdida_sin_visita_perdida_o_de_otro_cliente_se_rechaza() -> None:
    tid, _, _, cliente = await _escenario()
    visita = await _visita_agendada(cliente)
    await _asistio(tid, visita, asistio=False)
    otro = _Cliente(tid, await _cliente(tid))
    assert (await otro.llamar("disponibilidad", {"perdida": True}))["error"] == "sin_visita_perdida"
    assert (await otro.llamar("agendar", {"perdida": True, "horario": 1}))["error"] == "sin_visita_perdida"


async def test_la_marca_equivocada_se_corrige_hasta_que_sale_la_encuesta() -> None:
    tid, _, _, cliente = await _escenario()
    visita = await _visita_agendada(cliente)
    await _asistio(tid, visita, asistio=False)
    await _asistio(tid, visita, asistio=True)  # el equipo corrige: sí asistió
    assert (await _visita(tid, visita.id)).estado == "realizada"
    assert await _enviar(tid, datetime.now(UTC) + timedelta(hours=3)) == 1
    await _asistio(tid, visita, asistio=False)  # la encuesta ya salió: no se retrocede
    assert (await _visita(tid, visita.id)).estado == "realizada"


async def test_las_columnas_nuevas_siguen_bajo_rls() -> None:
    from core.db.session import get_session

    tid, _, _, cliente = await _escenario()
    visita = await _visita_agendada(cliente)
    await _asistio(tid, visita)
    otro, _, _, _ = await _escenario()
    from core.shared.tenant import tenant_scope

    async with tenant_scope(otro), get_session() as session:
        cuantas = (await session.execute(text("select count(*) from pack_inmobiliario_visitas where resultado_at is not null"))).scalar_one()
    assert cuantas == 0
