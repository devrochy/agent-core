"""Política por negocio de los crons (ADR-0201): funciones puras.

La lectura/escritura de `tenant_cron_configs` y el aislamiento RLS se prueban en
`tests/integration/test_crons_negocio.py` (requiere Postgres y Redis).
"""

from __future__ import annotations

from datetime import datetime

import pytest

from core.admin import crons_negocio_service as svc
from core.shared.tiempo_negocio import ZONA_POR_DEFECTO, zona


def _local(anio: int, mes: int, dia: int, hora: int, minuto: int = 0) -> datetime:
    return datetime(anio, mes, dia, hora, minuto, tzinfo=zona("America/Bogota"))


def test_sin_ventana_siempre_corre():
    assert svc.en_ventana(_local(2026, 11, 16, 3), None) is True
    assert svc.en_ventana(_local(2026, 11, 16, 3), {}) is True


def test_dentro_y_fuera_de_la_ventana():
    ventana = {"desde": "08:00", "hasta": "18:00", "dias": list(range(7))}
    assert svc.en_ventana(_local(2026, 11, 16, 8), ventana) is True
    assert svc.en_ventana(_local(2026, 11, 16, 12), ventana) is True
    assert svc.en_ventana(_local(2026, 11, 16, 18), ventana) is True
    assert svc.en_ventana(_local(2026, 11, 16, 7, 59), ventana) is False
    assert svc.en_ventana(_local(2026, 11, 16, 18, 1), ventana) is False


def test_los_dias_se_respetan():
    # 2026-11-16 es lunes (weekday 0).
    ventana = {"desde": "08:00", "hasta": "18:00", "dias": [0, 2, 4]}
    assert svc.en_ventana(_local(2026, 11, 16, 9), ventana) is True
    assert svc.en_ventana(_local(2026, 11, 17, 9), ventana) is False


def test_ventana_que_cruza_la_medianoche():
    # Empieza el lunes a las 22:00 y termina el martes a las 02:00.
    ventana = {"desde": "22:00", "hasta": "02:00", "dias": [0]}
    assert svc.en_ventana(_local(2026, 11, 16, 23), ventana) is True
    assert svc.en_ventana(_local(2026, 11, 17, 1), ventana) is True
    assert svc.en_ventana(_local(2026, 11, 17, 3), ventana) is False
    # El martes a la 01:00 cuenta como lunes (día de inicio), no como martes.
    ventana_sin_lunes = {"desde": "22:00", "hasta": "02:00", "dias": [1]}
    assert svc.en_ventana(_local(2026, 11, 17, 1), ventana_sin_lunes) is False


def test_validar_ventana_normaliza():
    assert svc._validar_ventana({"desde": "08:00", "hasta": "18:00"}) == {
        "desde": "08:00",
        "hasta": "18:00",
        "dias": list(range(7)),
    }
    assert svc._validar_ventana({"desde": "08:00", "hasta": "18:00", "dias": [5, 1, 5]}) == {
        "desde": "08:00",
        "hasta": "18:00",
        "dias": [1, 5],
    }
    assert svc._validar_ventana(None) is None


@pytest.mark.parametrize(
    "ventana",
    [
        {"desde": "8", "hasta": "18:00"},
        {"desde": "08:00", "hasta": "25:00"},
        {"desde": "08:00", "hasta": "18:00", "dias": [7]},
        {"desde": "08:00", "hasta": "18:00", "dias": "lunes"},
    ],
)
def test_validar_ventana_rechaza_lo_invalido(ventana):
    with pytest.raises(svc.CronNegocioInvalido):
        svc._validar_ventana(ventana)


@pytest.mark.asyncio
async def test_un_cron_de_plataforma_siempre_corre_sin_leer_la_base():
    politica = await svc.politica(
        "00000000-0000-0000-0000-000000000001", "core.billing_renovacion"
    )
    assert politica.debe_correr is True
    assert politica.motivo is None


@pytest.mark.asyncio
async def test_un_cron_desconocido_corre_por_defecto():
    politica = await svc.politica(
        "00000000-0000-0000-0000-000000000001", "core.no_existe"
    )
    assert politica.debe_correr is True


def test_zona_invalida_cae_a_la_del_negocio():
    assert str(zona("No/Existe")) == ZONA_POR_DEFECTO
    assert str(zona(None)) == ZONA_POR_DEFECTO


@pytest.mark.asyncio
@pytest.mark.parametrize(("hora", "motivo"), [(22, None), (10, svc.OMITIDA_FUERA_DE_HORA)])
async def test_un_cron_con_hora_local_solo_corre_a_su_hora(monkeypatch, hora, motivo):
    """Sin configuración del negocio rige `hora_local_por_defecto` del catálogo (22 h en Bogotá)."""

    async def _sin_config(*_a, **_k):
        return None

    async def _bogota(*_a, **_k):
        return zona("America/Bogota")

    monkeypatch.setattr(svc, "cargar", _sin_config)
    monkeypatch.setattr(svc, "zona_del_negocio", _bogota)
    politica = await svc.politica(
        "00000000-0000-0000-0000-000000000001",
        "pack_subscriptions.generar_cargos",
        ahora=_local(2026, 11, 16, hora),
    )
    assert politica.motivo == motivo


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("modulo", "job"),
    [
        ("pack_subscriptions.jobs", "_expirar_inscripciones"),
        ("pack_subscriptions.jobs", "_generar_cargos"),
        ("pack_subscriptions.jobs", "_marcar_vencidas"),
        ("pack_subscriptions.jobs", "_avisos_de_cobro"),
        ("pack_calendar.jobs", "_recordatorios_de_citas"),
    ],
)
async def test_el_job_le_pasa_su_reloj_a_la_politica(monkeypatch, modulo, job):
    """El job y la política miran el mismo reloj: el `now` del job llega como `ahora`."""
    import importlib
    import uuid

    jobs = importlib.import_module(modulo)
    recibido: list[datetime | None] = []

    async def _ids():
        return [uuid.UUID("00000000-0000-0000-0000-000000000001")]

    async def _debe_correr(_tid, _cron, *, ahora=None):
        recibido.append(ahora)
        return False

    monkeypatch.setattr(jobs, "_tenant_ids", _ids)
    monkeypatch.setattr(jobs, "debe_correr", _debe_correr)
    momento = _local(2026, 11, 16, 3)
    await getattr(jobs, job)(momento)
    assert recibido == [momento]


# ------------------------------------------------------------------ visibilidad por plan y configuración (HU-CFG-17)
TID = "00000000-0000-0000-0000-0000000000aa"


def _plan(monkeypatch, *, frena: dict[str, str | None]):
    """`frena[tipo]` = plan_id que frena ese nivel, o None si el plan lo incluye."""
    from core.billing import campanas_del_plan

    async def _frena(_tid, tipo, **_k):
        return frena.get(tipo)

    monkeypatch.setattr(campanas_del_plan, "plan_que_frena", _frena)


def _captar_leads(monkeypatch, tiene: bool):
    async def _tiene(_tid):
        return tiene

    monkeypatch.setattr(svc, "_tiene_captar_leads", _tiene)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cron", "frena", "tiene_leads", "esperado"),
    [
        # Seguimiento de leads: necesita campañas completas Y Captar leads.
        ("core.leads_follow_up", {}, True, True),
        ("core.leads_follow_up", {"completas": "basic"}, True, False),
        ("core.leads_follow_up", {}, False, False),
        # Recordatorios de seguimiento: solo Captar leads (no depende del plan).
        ("core.leads_recordar_seguimientos", {"completas": "basic"}, True, True),
        ("core.leads_recordar_seguimientos", {}, False, False),
        # Cotizaciones: campañas completas.
        ("pack_commerce.follow_up_quotes", {}, False, True),
        ("pack_commerce.follow_up_quotes", {"completas": "basic"}, False, False),
        # Recordatorios de citas: no se ocultan por plan (en Free dejan el recordatorio `failed` con su motivo).
        ("pack_calendar.recordatorios_de_citas", {"completas": "basic", "recordatorios": "free"}, False, True),
        # Sin requisito: siempre.
        ("core.memory_consolidation", {"completas": "basic", "recordatorios": "free"}, False, True),
    ],
)
async def test_disponible_para_sigue_el_plan_y_la_configuracion(monkeypatch, cron, frena, tiene_leads, esperado):
    _plan(monkeypatch, frena=frena)
    _captar_leads(monkeypatch, tiene_leads)
    assert await svc.disponible_para(TID, svc.CATALOGO[cron]) is esperado


@pytest.mark.asyncio
async def test_politica_no_corre_un_cron_no_disponible_y_no_toca_la_config(monkeypatch):
    _plan(monkeypatch, frena={"completas": "basic"})
    _captar_leads(monkeypatch, True)

    async def _explota(*_a, **_k):
        raise AssertionError("no debe leer la configuración de un cron que el negocio no tiene")

    monkeypatch.setattr(svc, "cargar", _explota)
    politica = await svc.politica(TID, "pack_commerce.follow_up_quotes")
    assert politica.debe_correr is False
    assert politica.motivo == svc.OMITIDA_NO_DISPONIBLE


@pytest.mark.asyncio
async def test_politica_falla_cerrada_si_no_puede_leer_el_plan(monkeypatch):
    from core.billing import campanas_del_plan

    async def _roto(*_a, **_k):
        raise RuntimeError("base caída")

    monkeypatch.setattr(campanas_del_plan, "plan_que_frena", _roto)
    politica = await svc.politica(TID, "pack_commerce.follow_up_quotes")
    assert politica.debe_correr is False
    assert politica.motivo == svc.OMITIDA_NO_DISPONIBLE


@pytest.mark.asyncio
async def test_la_lista_falla_abierta_si_no_puede_leer_el_plan(monkeypatch):
    """Una falla transitoria no esconde lo que el negocio sí tiene (la escritura y el historial igual)."""
    from core.billing import campanas_del_plan

    async def _roto(*_a, **_k):
        raise RuntimeError("base caída")

    monkeypatch.setattr(campanas_del_plan, "plan_que_frena", _roto)
    assert await svc._disponible_tolerante(TID, svc.CATALOGO["pack_commerce.follow_up_quotes"]) is True


@pytest.mark.asyncio
async def test_fijar_un_cron_oculto_no_escribe_nada(monkeypatch):
    _plan(monkeypatch, frena={"completas": "basic"})

    def _sesion_prohibida(*_a, **_k):
        raise AssertionError("no debe abrir sesión: el cron no es de este negocio")

    monkeypatch.setattr(svc, "get_session", _sesion_prohibida)
    with pytest.raises(svc.CronNegocioNoEncontrado):
        await svc.fijar(TID, "pack_commerce.follow_up_quotes", habilitada=False)


@pytest.mark.asyncio
async def test_el_historial_de_un_cron_oculto_no_existe(monkeypatch):
    _plan(monkeypatch, frena={"completas": "basic"})
    with pytest.raises(svc.CronNegocioNoEncontrado):
        await svc.historial(TID, "pack_commerce.follow_up_quotes")


def test_los_crons_del_core_visibles_se_agrupan_como_plataforma():
    assert svc._modulo_visible(svc.CATALOGO["core.memory_consolidation"]) == "Plataforma"
    assert svc._modulo_visible(svc.CATALOGO["core.cliente_esperando"]) == "Plataforma"
    assert svc._modulo_visible(svc.CATALOGO["core.leads_follow_up"]) == "Comercio y CRM"
    # El orden de los grupos sigue a MODULOS: «Plataforma» va al final.
    assert svc._orden_del_modulo("Plataforma") > svc._orden_del_modulo("Comercio y CRM")
