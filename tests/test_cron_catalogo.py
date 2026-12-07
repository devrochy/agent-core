"""Catálogo de crons (ADR-0183): guardia en los dos sentidos contra el beat real.

- Cada entrada del `beat_schedule` (core y packs) tiene su metadata: un cron nuevo sin clasificar
  rompe el CI.
- Cada entrada del catálogo existe en el beat y su horario por defecto es el del código.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime

import pytest

from core.tasks.cron_catalog import (
    CATALOGO,
    MODULOS,
    CronMeta,
    parse_expression,
    validate_schedule,
)


@pytest.fixture(scope="module")
def beat() -> dict:
    from core.tasks.celery_app import _load_plugins, celery

    _load_plugins()
    # Otros tests registran crons de prueba (`pack_cron_prueba*`) en el beat global: no son reales.
    return {n: e for n, e in celery.conf.beat_schedule.items() if not n.startswith("pack_cron_prueba")}


def _pack_instalado(nombre: str) -> bool:
    prefijo = nombre.split(".")[0]
    return prefijo.startswith("core") or importlib.util.find_spec(prefijo) is not None


def test_todo_cron_del_beat_esta_clasificado(beat):
    sin_meta = sorted(set(beat) - set(CATALOGO))
    assert sin_meta == [], (
        f"Crons sin metadata en core/tasks/cron_catalog.py: {sin_meta}. "
        "Agrégalos al catálogo con su módulo y su horario."
    )


def test_todo_cron_del_catalogo_existe_en_el_beat(beat):
    # Los de un pack no instalado en este entorno no pueden estar en el beat.
    faltan = sorted(n for n in CATALOGO if n not in beat and _pack_instalado(n))
    assert faltan == [], f"Entradas del catálogo que ya no existen en el beat: {faltan}"


def test_el_horario_por_defecto_coincide_con_el_codigo(beat):
    distintos = []
    for nombre, meta in CATALOGO.items():
        if nombre not in beat:
            continue
        real = beat[nombre]["schedule"]
        if meta.interval_s is not None:
            ok = float(real.run_every.total_seconds()) == meta.interval_s if hasattr(real, "run_every") else real == meta.interval_s
        else:
            ok = parse_expression(meta.default) == real
        if not ok:
            distintos.append((nombre, meta.default or meta.interval_s, real))
    assert distintos == [], f"El catálogo y el código tienen horarios distintos: {distintos}"


def test_los_modulos_del_catalogo_estan_declarados():
    desconocidos = sorted({m.module for m in CATALOGO.values()} - set(MODULOS))
    assert desconocidos == []


def test_los_crons_de_intervalo_fijo_no_son_reprogramables():
    with pytest.raises(ValueError):
        CronMeta("x", "Plataforma", "x", "x", None, interval_s=30.0)  # reprogramable por defecto
    with pytest.raises(ValueError):
        CronMeta("x", "Plataforma", "x", "x", None)  # ni default ni intervalo
    with pytest.raises(ValueError):
        CronMeta("x", "Plataforma", "x", "x", "* * * * *", interval_s=30.0, reprogramable=False)


@pytest.mark.parametrize("expr", ["* * * * *", "*/15 * * * *", "30 9,15,20 * * *", "0 4 * * 1-5", "5 3 1 */2 *"])
def test_expresiones_validas(expr):
    assert validate_schedule(expr) == expr


def test_normaliza_espacios():
    assert validate_schedule("  0   4  * *   * ") == "0 4 * * *"


@pytest.mark.parametrize(
    "expr",
    ["", "* * * *", "* * * * * *", "61 * * * *", "* 25 * * *", "a b c d e", "@daily", "*/0 * * * *", "0 4 * * MON"],
)
def test_expresiones_invalidas(expr):
    with pytest.raises(ValueError):
        validate_schedule(expr)


def test_proxima_ejecucion_es_estrictamente_posterior():
    from core.admin.crons_service import proxima_ejecucion

    ahora = datetime(2026, 11, 2, 12, 34, 56, tzinfo=UTC)
    assert proxima_ejecucion("*/15 * * * *", ahora) == datetime(2026, 11, 2, 12, 45, tzinfo=UTC)
    assert proxima_ejecucion("0 13 * * *", ahora) == datetime(2026, 11, 2, 13, 0, tzinfo=UTC)
    assert proxima_ejecucion("0 13 * * *", datetime(2026, 11, 2, 13, 30, tzinfo=UTC)) == datetime(
        2026, 11, 3, 13, 0, tzinfo=UTC
    )
    assert proxima_ejecucion("0 13 * * *", datetime(2026, 11, 2, 12, 0, tzinfo=UTC)) == datetime(
        2026, 11, 2, 13, 0, tzinfo=UTC
    )
    # Justo en el minuto de disparo: el siguiente, no el mismo.
    assert proxima_ejecucion("*/15 * * * *", datetime(2026, 11, 2, 12, 45, tzinfo=UTC)) == datetime(
        2026, 11, 2, 13, 0, tzinfo=UTC
    )


# --------------------------------------------------------------------------- política por negocio (ADR-0198)
def test_todo_cron_tiene_un_ambito_valido():
    from core.tasks.cron_catalog import AMBITOS

    invalidos = sorted(n for n, m in CATALOGO.items() if m.ambito not in AMBITOS)
    assert invalidos == [], f"Crons con ámbito inválido: {invalidos}"


def test_solo_los_crons_de_negocio_se_configuran():
    malos = sorted(
        n for n, m in CATALOGO.items() if m.ambito == "plataforma" and (m.configurable or m.hora_local or m.ventana)
    )
    assert malos == [], f"Crons de plataforma con configuración por negocio: {malos}"


def test_hora_ventana_y_parametros_exigen_configurable():
    malos = sorted(
        n
        for n, m in CATALOGO.items()
        if (m.hora_local or m.ventana or m.parametros) and not m.configurable
    )
    assert malos == [], f"Crons con hora/ventana/parámetros pero no configurables: {malos}"


def test_los_parametros_siempre_son_de_un_pack():
    malos = sorted(n for n, m in CATALOGO.items() if m.parametros and m.pack is None)
    assert malos == [], f"Crons con parámetros sin pack: {malos}"


def test_los_crons_de_pack_son_de_negocio():
    malos = sorted(n for n, m in CATALOGO.items() if m.pack is not None and m.ambito != "negocio")
    assert malos == [], f"Crons de pack que no son de negocio: {malos}"


def test_la_pantalla_de_automatizaciones_tiene_crons():
    """El dueño tiene algo que ver: los crons de negocio no pueden quedar vacíos."""
    de_negocio = sorted(n for n, m in CATALOGO.items() if m.ambito == "negocio" and m.configurable)
    assert de_negocio, "Ningún cron configurable por negocio: la pantalla de Automatizaciones quedaría vacía."
    # Los packs con automatizaciones visibles están representados.
    assert {
        "core.leads_follow_up",
        "pack_calendar.recordatorios_de_citas",
        "pack_cobranza.marcar_mora",
        "pack_subscriptions.avisos_de_cobro",
    } <= set(de_negocio)


def test_los_niveles_de_campanas_del_catalogo_son_los_del_plan():
    """HU-CFG-17: el catálogo copia los niveles para no importar `core.billing`; no pueden desincronizarse."""
    from core.billing.campanas_del_plan import NIVELES
    from core.tasks.cron_catalog import NIVELES_CAMPANAS

    assert set(NIVELES_CAMPANAS) == set(NIVELES) - {"ninguna"}


def test_la_visibilidad_por_negocio_solo_la_tienen_crons_de_negocio():
    malos = sorted(
        n
        for n, m in CATALOGO.items()
        if (m.requiere_campanas or m.requiere_config or m.modulo_negocio) and m.ambito != "negocio"
    )
    assert malos == [], f"Crons de plataforma con visibilidad por negocio: {malos}"


@pytest.mark.parametrize(
    ("nombre", "campanas", "config"),
    [
        ("core.leads_follow_up", "completas", "captar_leads"),
        ("core.leads_recordar_seguimientos", None, "captar_leads"),
        ("pack_commerce.follow_up_quotes", "completas", None),
        # Los recordatorios de citas NO se ocultan por plan: en Free el cron deja cada recordatorio como `failed` con el
        # motivo (HU-BILL-26, `test_campanas_por_plan_db`) y esa traza es parte del diseño.
        ("pack_calendar.recordatorios_de_citas", None, None),
    ],
)
def test_los_crons_con_requisito_de_plan_o_config_lo_declaran(nombre, campanas, config):
    meta = CATALOGO[nombre]
    assert (meta.requiere_campanas, meta.requiere_config) == (campanas, config)


def test_memoria_y_avisos_se_ven_como_plataforma_al_negocio():
    assert CATALOGO["core.memory_consolidation"].modulo_negocio == "Plataforma"
    assert CATALOGO["core.cliente_esperando"].modulo_negocio == "Plataforma"
    # El master sigue viéndolos en su módulo de siempre.
    assert CATALOGO["core.memory_consolidation"].module == "Memoria e IA"


@pytest.mark.parametrize("campo", ["requiere_campanas", "requiere_config"])
def test_un_requisito_desconocido_se_rechaza(campo):
    from core.tasks.cron_catalog import CronMeta

    with pytest.raises(ValueError, match="desconocido"):
        CronMeta("x.y", "Comercio y CRM", "X", "x", "0 * * * *", ambito="negocio", configurable=True, **{campo: "nada"})


def test_todo_cron_de_negocio_tiene_un_ajuste_y_solo_uno():
    """HU-CFG-19: cada automatización se ve en un único ajuste (su pack, Captar leads o lo general)."""
    for meta in CATALOGO.values():
        if meta.ambito == "negocio":
            assert meta.ajuste is not None, f"{meta.name} no tiene ajuste donde mostrarse"
        else:
            assert meta.ajuste is None, f"{meta.name} es de plataforma y no tiene ajuste de negocio"


@pytest.mark.parametrize(
    ("nombre", "ajuste"),
    [
        ("pack_subscriptions.recordatorio_vencimiento", "pack_subscriptions"),
        ("core.leads_follow_up", "captar_leads"),
        ("core.leads_recordar_seguimientos", "captar_leads"),
        ("core.memory_consolidation", "plataforma"),
        ("core.cliente_esperando", "plataforma"),
    ],
)
def test_el_ajuste_de_cada_cron_conocido(nombre, ajuste):
    meta = CATALOGO.get(nombre)
    if meta is None:  # el nombre de un cron de pack puede cambiar; el resto es contrato
        pytest.skip(f"{nombre} ya no existe")
    assert meta.ajuste == ajuste
