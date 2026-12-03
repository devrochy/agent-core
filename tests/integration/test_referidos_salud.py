"""HU-REF-16 (SPEC-55, ADR-0214 §10) · métricas y salud del programa de referidos contra Postgres real.

- el flujo de punta a punta emite las transiciones, los créditos y la corrida del cron, sin ids ni datos del negocio;
- `referral_salud()` mide la edad de la fila vencida y del regalo pendiente, y cuenta la fila que no coincide con el abono;
- las esperas por tope o ciclo no cuentan como atascadas;
- `referral_salud()` es definer: devuelve solo números y funciona sin `tenant_scope`.
"""

from __future__ import annotations

import os
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text

# Los fixtures y ayudas de HU-REF-08 (el vendedor con el programa encendido, la limpieza de trabajo ajeno).
from test_referidos_liberacion import (  # noqa: F401
    _abonos,
    _en_espera,
    _fila,
    _sin_otorgados_al_terminar,
    _sin_trabajo_ajeno,
    _sql,
    _vence,
    vendedor,  # fixture usada por `usefixtures`
)

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.usefixtures("vendedor"),  # programa encendido en un vendedor propio
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


class _Registro:
    def __init__(self) -> None:
        self.puntos: list[tuple[float, dict[str, str]]] = []

    def add(self, valor: float, atributos: dict[str, str] | None = None) -> None:
        self.puntos.append((valor, dict(atributos or {})))

    record = add


@pytest.fixture
def contadores(monkeypatch: pytest.MonkeyPatch) -> dict[str, _Registro]:
    import core.observability.metricas_negocio as mn

    nombres = ("_ref_transiciones", "_ref_creditos", "_ref_antiabuso", "_ref_tool", "_ref_reversa", "_ref_cron", "_ref_cron_fallos")
    registros = {n: _Registro() for n in nombres}
    for nombre, registro in registros.items():
        monkeypatch.setattr(mn, nombre, registro)
    return registros


async def _envejecer(fila_id: Any, *, horas: int) -> None:
    """`libera_en` y `otorgado_en` quedan inmutables para la app: se mueven como dueño, sin el trigger (solo prueba)."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.config import get_settings

    settings = get_settings()
    engine = create_async_engine(settings.migrations_database_url or settings.database_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SET LOCAL session_replication_role = replica"))
            await conn.execute(
                text(
                    "update referrals set libera_en = libera_en - make_interval(hours => :h), "
                    "otorgado_en = otorgado_en - make_interval(hours => :h) where id = :i"
                ),
                {"h": horas, "i": fila_id},
            )
    finally:
        await engine.dispose()


async def _salud() -> Any:
    from core.db.session import get_session

    async with get_session() as session:
        return (await session.execute(text("select vencida_s, regalo_pendiente_s, inconsistentes from referral_salud()"))).one()


async def test_ref16_el_flujo_emite_transiciones_creditos_y_corrida_sin_datos_del_negocio(contadores) -> None:
    from core.referrals import liberacion

    referidor, referido, fila = await _en_espera()
    resumen = await liberacion.liberar(_vence(fila))
    assert resumen == {"otorgado": 1, "regalo_entregado": 1}

    transiciones = [atributos for _, atributos in contadores["_ref_transiciones"].puntos]
    for esperada in ({"a_estado": "atribuido", "motivo": "ok"}, {"a_estado": "en_espera", "motivo": "ok"}, {"a_estado": "otorgado", "motivo": "ok"}):
        assert esperada in transiciones
    assert sorted((v, a["rol"], a["plan"]) for v, a in contadores["_ref_creditos"].puntos) == [
        (1_500, "referido", "basic"),
        (3_000, "referidor", "basic"),
    ]
    assert [a for _, a in contadores["_ref_cron"].puntos] == [{"job": "liberar"}]
    assert contadores["_ref_cron_fallos"].puntos == []

    # Sin PII: ninguna etiqueta lleva ids, ni del referido, ni del referidor, ni de la fila.
    prohibidos = {str(referidor), str(referido), str(fila.id), fila.codigo}
    for registro in contadores.values():
        for _, atributos in registro.puntos:
            assert not (prohibidos & set(atributos.values())), atributos
            assert all(len(v) <= 64 and ("@" not in v) for v in atributos.values())


async def test_ref16_la_reversa_emite_anulado_y_la_reversa_tras_otorgar_su_contador(contadores, monkeypatch) -> None:
    from core.referrals import liberacion
    from core.referrals.consumidores import aplicar_reversa
    from core.shared import alerts

    async def _sin_slack(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(alerts, "send_alert", _sin_slack)
    referidor, referido, fila = await _en_espera()
    assert await aplicar_reversa(fila.id, referidor, referido, fila.pago_id) == "anulado"
    assert {"a_estado": "anulado", "motivo": "pago_revertido"} in [a for _, a in contadores["_ref_transiciones"].puntos]
    assert contadores["_ref_reversa"].puntos == []

    referidor, referido, fila = await _en_espera()
    await liberacion.liberar(_vence(fila))
    assert await aplicar_reversa(fila.id, referidor, referido, fila.pago_id) == "marcado"
    assert contadores["_ref_reversa"].puntos == [(1, {})]
    # Replay: la marca ya está puesta y no se cuenta dos veces.
    assert await aplicar_reversa(fila.id, referidor, referido, fila.pago_id) == "ya_marcado"
    assert contadores["_ref_reversa"].puntos == [(1, {})]


async def test_ref16_salud_mide_la_fila_vencida_el_regalo_pendiente_y_la_inconsistencia() -> None:
    from core.db.models import CreditGrant
    from core.db.session import get_session
    from core.referrals import liberacion
    from core.shared.tenant import tenant_scope

    antes = await _salud()
    referidor, _, fila = await _en_espera()
    previa = (await _salud()).vencida_s
    assert previa is None or previa < 3600  # aún no vence: no es un atasco

    await _envejecer(fila.id, horas=15 * 24 + 30)  # venció hace unas 30 h
    despues = await _salud()
    assert despues.vencida_s is not None and 29 * 3600 < despues.vencida_s < 31 * 3600

    # Un abono del referidor con la fila todavía `en_espera`: el estado y el abono no coinciden.
    from sqlalchemy import select

    from core.billing.periodos import ventana_mensual
    from core.db.models import TenantSubscription

    ahora = fila.libera_en + timedelta(days=1)
    async with tenant_scope(referidor):
        async with get_session() as session:
            sub = (await session.execute(select(TenantSubscription).where(TenantSubscription.tenant_id == referidor))).scalar_one()
            ciclo, _ = ventana_mensual(sub.period_start, sub.dia_ancla, ahora)
            session.add(CreditGrant(tenant_id=referidor, ciclo=ciclo, tipo="bonificacion", creditos=3_000, origen=f"referral:{fila.id}:referidor"))
    inconsistente = await _salud()
    assert inconsistente.inconsistentes == antes.inconsistentes + 1

    # Un otorgado sano no cuenta: se anula la fila inconsistente a mano y se libera otra.
    await _sql(referidor, "update referrals set estado = 'anulado', motivo_codigo = 'limpieza_de_prueba', anulado_en = now() where id = :i", i=fila.id)
    r2, _, f2 = await _en_espera()
    assert await liberacion.liberar(_vence(f2)) == {"otorgado": 1, "regalo_entregado": 1}
    assert len(await _abonos(r2, f"referral:{f2.id}:referidor")) == 1
    sano = await _salud()
    # El anulado con abono sigue contando (el abono no se deshace); el otorgado sano no suma.
    assert sano.inconsistentes == antes.inconsistentes + 1


async def test_ref16_una_espera_por_tope_no_cuenta_como_atascada() -> None:

    referidor, _, fila = await _en_espera()
    await _envejecer(fila.id, horas=15 * 24 + 30)
    assert (await _salud()).vencida_s is not None
    # Se marca el motivo de espera como lo hace el cron cuando topa; la fila vencida deja de contar.
    await _sql(referidor, "update referrals set ultimo_motivo_espera = 'tope_mensual', intentos_liberacion = 1 where id = :i", i=fila.id)
    assert (await _salud()).vencida_s is None


async def test_ref16_la_funcion_devuelve_solo_numeros_y_la_ejecuta_la_app_sin_scope() -> None:
    from core.db.session import get_session

    async with get_session() as session:
        fila = (await session.execute(text("select * from referral_salud()"))).one()
    assert len(fila) == 3
    assert all(v is None or isinstance(v, (int, float)) for v in fila)


async def test_ref16_la_sonda_mide_con_la_base_real_y_la_configuracion_va_aparte() -> None:
    from core.observability import sondas

    medicion = await sondas._referidos()
    assert set(medicion) == {"overdue", "gift", "inconsistent"}
    assert all(isinstance(v, float) and v >= 0 for v in medicion.values())
    # El vendedor del fixture tiene el programa encendido.
    assert await sondas._referidos_activo() == 1.0
