"""Pausa por agente con el loop real y un modelo guionado (HU-ARCH-38, ADR-0200). Sin LLM.

Negocio con Ventas (por defecto) y Agenda publicados (los helpers de `test_enrutamiento_especialistas`):

- **Especialista pausado:** el disparador iría a Agenda, pero atiende Ventas; el dueño no cambia y al reanudar
  Agenda vuelve a atender.
- **Sin a quién pasar:** pausar al de por defecto da 409, pero el estado llega igual si se publica una versión
  cuyo por defecto ya estaba pausado. El turno se cierra en silencio con `default_agent_paused` y una sola alerta
  por conexión (enmienda 2026-12-19 de ADR-0200; antes `kill_switch`).
- **Episodio abierto en la release vieja:** publicada otra versión con otro por defecto, pausar al anterior no deja
  en silencio a las conversaciones que seguían en la vieja: pasan a la activa.
- **No se archiva un agente publicado** aunque el borrador ya no lo tenga (el incidente del 2026-12-15).
- **Sin publicar:** pausar y reanudar no crea ninguna release.
- **Aislamiento:** pausar el agente de un negocio no cambia el otro.
- **No se pausa el Coordinador.**
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from test_enrutamiento_especialistas import (
    DEMO,
    _con_dos_especialistas,
    _conversacion,
    _decision,
    _dueno,
    _modules,
    _por_defecto,
    _publicar_release,
    _sql,
    _turno,
)

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


async def _agente(tid: uuid.UUID, key: str) -> uuid.UUID:
    ((agent_id,),) = await _sql(tid, "select id from agents where key = :k and deleted_at is null", k=key)
    return agent_id


async def _pausar(tid: uuid.UUID, key: str, pausar: bool = True) -> None:
    from core.agents import versiones
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await versiones.pausar_agente(tid, await _agente(tid, key), pausar=pausar, admin_id=None, motivo="prueba")


async def _agenda_por_defecto_sin_promover(tid: uuid.UUID, cid: uuid.UUID) -> uuid.UUID:
    """Una versión construida, sin publicar, con Agenda por defecto."""
    from core.releases.build import construir
    from core.shared.tenant import tenant_scope

    await _por_defecto(tid, cid, await _agente(tid, "agenda"))
    async with tenant_scope(tid):
        return (await construir(tid, cid, actor="test", modules=_modules())).release_id


async def _por_defecto_pausado_al_publicar(tid: uuid.UUID, cid: uuid.UUID) -> uuid.UUID:
    """Deja al de por defecto en pausa por la vía que sigue abierta a propósito: volver atrás. Se publica Agenda por
    defecto, después Ventas, se pausa Agenda y se vuelve a la primera. Devuelve la release activa."""
    from core.releases.promocion import rollback
    from core.shared.tenant import tenant_scope

    await _por_defecto(tid, cid, await _agente(tid, "agenda"))
    con_agenda = await _publicar_release(tid, cid)
    await _por_defecto(tid, cid, await _agente(tid, "ventas"))
    async with tenant_scope(tid):
        cambio = await rollback(tid, cid, actor="test")  # a la primera, con Ventas por defecto
    assert cambio.to_release_id != con_agenda
    await _pausar(tid, "agenda")
    async with tenant_scope(tid):
        await rollback(tid, cid, actor="test", to_release_id=con_agenda)
    return con_agenda


async def test_no_se_publica_una_version_con_el_de_por_defecto_en_pausa() -> None:
    from core.releases import canary
    from core.releases.promocion import ConflictoDeRelease, promover
    from core.shared.tenant import tenant_scope

    tid, cid, _ = await _con_dos_especialistas()
    await _pausar(tid, "agenda")
    nueva = await _agenda_por_defecto_sin_promover(tid, cid)
    antes = await _sql(tid, "select active_release_id, canary_release_id from channel_connections where id = :c", c=cid)
    async with tenant_scope(tid):
        with pytest.raises(ConflictoDeRelease) as al_publicar:
            await promover(tid, cid, nueva, actor="test")
        with pytest.raises(ConflictoDeRelease) as al_probar:
            await canary.iniciar(tid, cid, nueva, percent=10, actor="test")
        with pytest.raises(ConflictoDeRelease) as forzado:  # saltar el gate no salta esto
            await promover(tid, cid, nueva, actor="test", forzado_por_master="urgente")
    assert {e.value.codigo for e in (al_publicar, al_probar, forzado)} == {"agente_por_defecto_pausado"}
    assert "Reanúdalo" in str(al_publicar.value)
    assert await _sql(tid, "select active_release_id, canary_release_id from channel_connections where id = :c", c=cid) == antes

    await _pausar(tid, "agenda", pausar=False)
    async with tenant_scope(tid):
        assert (await promover(tid, cid, nueva, actor="test")).to_release_id == nueva


async def _alertas(monkeypatch: Any) -> list[tuple[str, str]]:
    """Las alertas que llegan a Slack (después de `send_alert_once`), sin red."""
    enviadas: list[tuple[str, str]] = []

    async def _enviar(title: str, detail: str, severity: str = "warning") -> None:
        enviadas.append((title, detail))

    monkeypatch.setattr("core.shared.alerts.send_alert", _enviar)
    return enviadas


async def _turnos(tid: uuid.UUID, conv: uuid.UUID) -> list[tuple[str, str | None]]:
    filas = await _sql(
        tid, "select outcome, blocked_by from core_decisions where conversation_id = :c order by created_at", c=conv
    )
    return [(f[0], f[1]) for f in filas]


async def _releases(tid: uuid.UUID) -> int:
    ((n,),) = await _sql(tid, "select count(*) from connection_releases")
    return int(n)


async def test_un_especialista_pausado_no_atiende_y_al_reanudar_vuelve(monkeypatch: Any) -> None:
    tid, _cid, inst = await _con_dos_especialistas()
    conv = await _conversacion(tid, _cid)
    await _turno(tid, conv, monkeypatch, ["¿Para qué día?"], texto=DEMO)
    assert await _dueno(tid, conv) == inst["agenda"], "sin pausa, el disparador pasa el turno a Agenda"

    releases_antes = await _releases(tid)
    await _pausar(tid, "agenda")
    await _turno(tid, conv, monkeypatch, ["Te ayudo yo."], texto=DEMO)
    d = await _decision(tid, conv)
    assert d["active_instance_id"] == str(inst["ventas"]), "atiende el agente por defecto"
    assert await _dueno(tid, conv) == inst["agenda"], "el dueño no cambia mientras dura la pausa"

    await _pausar(tid, "agenda", pausar=False)
    await _turno(tid, conv, monkeypatch, ["¿Para qué día?"], texto="gracias")
    assert (await _decision(tid, conv))["active_instance_id"] == str(inst["agenda"]), "al reanudar vuelve"
    assert await _releases(tid) == releases_antes, "pausar y reanudar no publica nada"


async def test_con_el_de_por_defecto_pausado_el_turno_se_cierra_en_silencio_con_su_motivo(monkeypatch: Any) -> None:
    tid, cid, _inst = await _con_dos_especialistas()
    await _por_defecto_pausado_al_publicar(tid, cid)
    conv = await _conversacion(tid, cid)
    alertas = await _alertas(monkeypatch)
    g = await _turno(tid, conv, monkeypatch, ["No debería responder."], texto="hola")
    await _turno(tid, conv, monkeypatch, ["Tampoco."], texto="¿hola?")
    assert await _turnos(tid, conv) == [("blocked", "default_agent_paused")] * 2, "no es el interruptor global"
    assert g.tools == [], "no se llamó al modelo"
    assert len(alertas) == 1, "una alerta por conexión, no una por turno"
    titulo, detalle = alertas[0]
    assert "agente por defecto" in titulo and str(cid) in detalle and "«agenda»" in detalle


async def test_el_de_por_defecto_de_la_release_no_se_pausa() -> None:
    from core.agents import versiones
    from core.shared.tenant import tenant_scope

    tid, cid, _ = await _con_dos_especialistas()
    # El borrador ya tiene otro por defecto, sin publicar: manda la release (el incidente del 2026-12-15).
    await _por_defecto(tid, cid, await _agente(tid, "agenda"))
    async with tenant_scope(tid):
        with pytest.raises(versiones.Conflicto) as exc:
            await versiones.pausar_agente(tid, await _agente(tid, "ventas"), pausar=True, admin_id=None, motivo="x")
    assert exc.value.codigo == "agent_is_default"
    assert "Publica antes una versión con otro agente por defecto" in str(exc.value)
    ((pausados,),) = await _sql(tid, "select count(*) from agents where paused_at is not null")
    assert pausados == 0


async def test_publicado_otro_por_defecto_el_episodio_abierto_pasa_a_la_activa(monkeypatch: Any) -> None:
    tid, cid, inst = await _con_dos_especialistas()
    conv = await _conversacion(tid, cid)
    await _turno(tid, conv, monkeypatch, ["Hola, soy Ventas."], texto="hola")
    await _por_defecto(tid, cid, await _agente(tid, "agenda"))
    nueva = await _publicar_release(tid, cid)
    await _pausar(tid, "ventas")  # ya no es el por defecto de la activa: se deja
    await _turno(tid, conv, monkeypatch, ["Te ayudo yo."], texto="¿sigues ahí?")
    assert await _turnos(tid, conv) == [("routed", None), ("routed", None)], "no queda en silencio"
    ((release,),) = await _sql(
        tid, "select release_id from core_decisions where conversation_id = :c order by created_at desc limit 1", c=conv
    )
    assert release == nueva, "el episodio abierto pasa a la release activa"
    assert (await _decision(tid, conv))["active_instance_id"] == str(inst["agenda"])


async def test_con_un_dueno_que_atiende_el_episodio_abierto_se_queda_en_su_release(monkeypatch: Any) -> None:
    """La release vieja tiene en pausa a su por defecto, pero la conversación es de Agenda: no salta a mitad de
    episodio (no se revalidan sus tareas)."""
    tid, cid, inst = await _con_dos_especialistas()
    conv = await _conversacion(tid, cid)
    await _turno(tid, conv, monkeypatch, ["¿Para qué día?"], texto=DEMO)
    assert await _dueno(tid, conv) == inst["agenda"]
    ((vieja,),) = await _sql(tid, "select release_id from conversations where id = :c", c=conv)
    await _por_defecto(tid, cid, await _agente(tid, "agenda"))
    await _publicar_release(tid, cid)
    await _pausar(tid, "ventas")
    await _turno(tid, conv, monkeypatch, ["Perfecto."], texto="gracias")
    assert await _turnos(tid, conv) == [("routed", None), ("routed", None)]
    ((release,),) = await _sql(tid, "select release_id from conversations where id = :c", c=conv)
    assert release == vieja, "con un dueño que atiende, la conversación sigue en su release"


async def test_no_se_archiva_un_agente_publicado_aunque_el_borrador_ya_no_lo_tenga() -> None:
    """El incidente: el borrador ya no tenía a Ventas (ninguna instancia viva), pero la release activa sí."""
    from core.agents import versiones
    from core.shared.tenant import tenant_scope

    tid, cid, _ = await _con_dos_especialistas()
    for key in ("ventas", "agenda"):  # el de por defecto y el que no lo es
        agente = await _agente(tid, key)
        await _sql(tid, "update agent_instances set deleted_at = now() where agent_id = :a", a=agente)
        async with tenant_scope(tid):
            with pytest.raises(versiones.Conflicto) as exc:
                await versiones.actualizar_agente(tid, agente, status="archived")
        assert exc.value.codigo == "agent_in_release", key
        ((estado,),) = await _sql(tid, "select status from agents where id = :a", a=agente)
        assert estado != "archived"
    # Sin release activa que lo congele, ya se archiva.
    await _sql(tid, "update channel_connections set active_release_id = null where id = :c", c=cid)
    async with tenant_scope(tid):
        await versiones.actualizar_agente(tid, await _agente(tid, "ventas"), status="archived")


async def test_un_especialista_que_no_es_el_de_por_defecto_se_pausa_sin_conflicto() -> None:
    tid, _cid, _ = await _con_dos_especialistas()
    await _pausar(tid, "agenda")
    ((pausados,),) = await _sql(tid, "select count(*) from agents where paused_at is not null")
    assert pausados == 1


async def test_pausar_un_agente_no_afecta_a_otro_negocio(monkeypatch: Any) -> None:
    tid_a, _cid_a, _ = await _con_dos_especialistas()
    tid_b, cid_b, inst_b = await _con_dos_especialistas()
    await _pausar(tid_a, "agenda")
    conv_b = await _conversacion(tid_b, cid_b)
    await _turno(tid_b, conv_b, monkeypatch, ["¿Para qué día?"], texto=DEMO)
    assert (await _decision(tid_b, conv_b))["active_instance_id"] == str(inst_b["agenda"])
    ((pausados_b,),) = await _sql(tid_b, "select count(*) from agents where paused_at is not null")
    assert pausados_b == 0


async def test_el_coordinador_no_se_pausa() -> None:
    from core.agents import versiones
    from core.shared.tenant import tenant_scope

    tid, _cid, _ = await _con_dos_especialistas()
    filas = await _sql(tid, "select id from agents where kind = 'core' and deleted_at is null")
    async with tenant_scope(tid):
        with pytest.raises(versiones.Conflicto) as exc:
            await versiones.pausar_agente(tid, filas[0][0], pausar=True, admin_id=None, motivo="x")
    assert exc.value.codigo == "agent_reserved"


async def test_no_se_pausa_el_agente_de_otro_negocio() -> None:
    from core.agents import versiones
    from core.shared.tenant import tenant_scope

    tid_a, _cid_a, _ = await _con_dos_especialistas()
    tid_b, _cid_b, _ = await _con_dos_especialistas()
    agenda_b = await _agente(tid_b, "agenda")
    async with tenant_scope(tid_a):
        with pytest.raises(versiones.AgenteNoEncontrado):
            await versiones.pausar_agente(tid_a, agenda_b, pausar=True, admin_id=None, motivo="x")
    ((pausados_b,),) = await _sql(tid_b, "select count(*) from agents where paused_at is not null")
    assert pausados_b == 0


async def test_con_bloqueo_ningun_agente_queda_en_la_ranura() -> None:
    """Otro camino que use la ranura (el toque de una opción directa) ve un turno sin release y niega las tools."""
    from core.db.models import Conversation
    from core.db.session import get_session
    from core.kernel.release_del_turno import fijar_release_del_turno
    from core.shared import release_vigente
    from core.shared.tenant import tenant_scope

    tid, cid, _ = await _con_dos_especialistas()
    await _por_defecto_pausado_al_publicar(tid, cid)
    conv = await _conversacion(tid, cid)
    async with tenant_scope(tid):
        async with get_session() as session:
            conversation = await session.get(Conversation, conv)
        token = release_vigente.abrir()
        try:
            asignacion = await fijar_release_del_turno(conversation, enrutar=False)
            assert asignacion is not None and asignacion.bloqueo == "default_agent_paused"
            assert release_vigente.vigente() is None and release_vigente.agente_del_turno() is None
            assert release_vigente.sin_release() and release_vigente.exige_concesion()
        finally:
            release_vigente.cerrar(token)
