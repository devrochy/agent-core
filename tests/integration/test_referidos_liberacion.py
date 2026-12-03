"""HU-REF-08 (SPEC-55, ADR-0214 §6) · liberación de los dos abonos, topes y recalificación contra Postgres real.

- la espera vencida abona al referidor y después al referido, una sola vez, y deja notificación y auditoría;
- apagado, antes de tiempo y con el referido suspendido o el pago caído no se abona (lo que corresponde se anula);
- referidor sin ciclo o suspendido: sigue en espera, reintento diario y a los 90 días `anulado`;
- topes por referidor (cantidad y créditos) y del programa: esperan al mes siguiente, no rechazan;
- falla entre los dos abonos: el cron `regalo_referido` reintenta y el abono entra una sola vez, aunque caiga en otro ciclo;
- un abono previo con la fila en espera deshace la transacción y alerta como crítico;
- dos corridas a la vez: una sola abona; la serie la da el candado de Postgres;
- `recalificar`: un pago sin evento califica y un atribuido sin pago vence.
"""

from __future__ import annotations

import asyncio
import os
import random
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text, update

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

_ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


@pytest.fixture
async def vendedor(monkeypatch: pytest.MonkeyPatch) -> uuid.UUID:
    """Un vendedor con el programa ENCENDIDO (es el primero de la allowlist, donde vive la configuración)."""
    from core.config import get_settings
    from core.db.models import Tenant
    from core.db.session import get_session
    from core.referrals import programa

    vid = uuid.uuid4()
    async with get_session() as session:
        session.add(Tenant(id=vid, name="Vendedor Ref08", slug=f"ref08-{vid.hex[:8]}", status="active"))
    monkeypatch.setenv("PROVISIONING_SELLER_TENANTS", str(vid))
    get_settings.cache_clear()
    await programa.fijar_activo(vid, encender=True, motivo="prueba de HU-REF-08", por="test")
    # El tope del programa suma lo otorgado del mes en TODA la base (y las pruebas comparten base): se sube para que
    # solo lo pruebe el test que lo mira.
    await programa.actualizar(vid, {"tope_creditos_mes_programa": 100_000_000}, por="test")
    yield vid
    get_settings.cache_clear()


@pytest.fixture(autouse=True, scope="module")
async def _sin_otorgados_al_terminar():
    """Los `otorgado` y sus abonos no se pueden borrar desde la app, y las migraciones 0161 y 0164 se NIEGAN a bajar con
    ellos (hay tests que suben y bajan sobre la misma base). Al terminar el módulo se quitan, como dueño y con los
    triggers de solo inserción apagados un instante (mismo recurso que `test_referrals_migracion`)."""
    yield
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.config import get_settings

    settings = get_settings()
    engine = create_async_engine(settings.migrations_database_url or settings.database_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("ALTER TABLE referrals DISABLE TRIGGER referrals_sin_borrar"))
            await conn.execute(text("ALTER TABLE credit_grants DISABLE TRIGGER credit_grants_inmutable"))
            await conn.execute(text("DELETE FROM credit_grants WHERE tipo = 'bonificacion' AND origen LIKE 'referral:%'"))
            await conn.execute(text("DELETE FROM referrals WHERE estado = 'otorgado'"))
            await conn.execute(text("ALTER TABLE credit_grants ENABLE TRIGGER credit_grants_inmutable"))
            await conn.execute(text("ALTER TABLE referrals ENABLE TRIGGER referrals_sin_borrar"))
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
async def _sin_trabajo_ajeno() -> None:
    """El cron es GLOBAL (`referral_trabajo_pendiente` recorre todos los negocios): lo que otras pruebas dejaron vivo
    (en espera, atribuido, regalo pendiente) se cierra antes de cada prueba para que los resúmenes y los topes sean de ésta."""
    from core.db.session import get_session

    for estado in ("en_espera", "atribuido", "otorgado"):
        while True:
            async with get_session() as session:
                filas = (
                    await session.execute(text("select id, tenant_id from referral_bandeja(:e, null, null, null, 100)"), {"e": estado})
                ).all()
            vivas = 0
            for fila in filas:
                if estado == "otorgado":
                    sentencia = (
                        "update referrals set regalo_referido_estado = 'omitido' "
                        "where id = :i and regalo_referido_estado = 'pendiente'"
                    )
                else:
                    sentencia = (
                        "update referrals set estado = 'anulado', motivo_codigo = 'limpieza_de_prueba', anulado_en = now() where id = :i"
                    )
                await _sql(fila.tenant_id, sentencia, i=fila.id)
                vivas += 1
            if estado == "otorgado" or not filas:
                break


# ------------------------------------------------------------------ armado
async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = f"ref08-{uuid.uuid4().hex[:8]}"
    tid, _ = await onboard_tenant(name=f"Ref08 {slug}", slug=slug, sembrar_ejemplos=False, plan="free")
    return tid


async def _codigo(referidor: uuid.UUID) -> str:
    from core.db.models import ReferralCode
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(referidor):
        async with get_session() as session:
            activo = (await session.execute(select(ReferralCode.codigo).where(ReferralCode.estado == "activo"))).scalar_one_or_none()
            if activo is not None:
                return activo
            codigo = "".join(random.choices(_ALFABETO, k=8))
            session.add(ReferralCode(tenant_id=referidor, codigo=codigo))
    return codigo


async def _pagar(tid: uuid.UUID, plan: str) -> None:
    from core.billing.periodos import periodo_de
    from core.billing.service import aplicar_pago_de_periodo
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    ahora = datetime.now(UTC)
    periodo = periodo_de(f"ref08-{tid.hex[:6]}", ahora, ahora.day, desde_cero=True)
    async with tenant_scope(tid):
        async with get_session() as s:
            await aplicar_pago_de_periodo(
                s, tid, plan_id=plan, periodo=periodo, provider="asistente",
                provider_reference=f"ref-{uuid.uuid4().hex[:8]}", now=ahora,
            )


async def _alta(referido: uuid.UUID, codigo: str) -> None:
    from core.db.session import get_session
    from core.events.outbox import emit_domain
    from core.referrals.consumidores import on_negocio_completado
    from core.shared.events import ON_NEGOCIO_COMPLETADO
    from core.shared.tenant import tenant_scope

    datos = {"origen": "manual", "plan_id": "free", "codigo_referido": codigo, "admin_id": None}
    async with tenant_scope(referido):
        async with get_session() as session:
            await emit_domain(
                session, tenant_id=referido, topic=ON_NEGOCIO_COMPLETADO, dedupe_key=f"negocio_completado:{referido}", payload=datos
            )
        await on_negocio_completado(**datos, tenant_id=str(referido))


async def _en_espera(referidor: uuid.UUID | None = None, plan: str = "basic") -> tuple[uuid.UUID, uuid.UUID, Any]:
    """Un referido `en_espera` (alta con código y pago de plan que califica). Devuelve (referidor, referido, fila)."""
    from core.referrals.consumidores import evaluar_calificacion

    referidor = referidor or await _negocio()
    referido = await _negocio()
    await _pagar(referido, plan)
    await _alta(referido, await _codigo(referidor))
    fila = await _fila(referidor, referido)
    assert fila.estado in ("atribuido", "en_espera")
    if fila.estado == "atribuido":
        await evaluar_calificacion(fila.id, referidor)
        fila = await _fila(referidor, referido)
    assert fila.estado == "en_espera", fila.estado
    return referidor, referido, fila


async def _fila(referidor: uuid.UUID, referido: uuid.UUID) -> Any:
    from core.db.models import Referral
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(referidor):
        async with get_session() as session:
            return (await session.execute(select(Referral).where(Referral.referido_tenant_id == referido))).scalar_one_or_none()


async def _abonos(tenant_id: uuid.UUID, origen: str | None = None) -> list[Any]:
    from core.db.models import CreditGrant
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id):
        async with get_session() as session:
            consulta = select(CreditGrant).where(CreditGrant.tenant_id == tenant_id, CreditGrant.tipo == "bonificacion")
            if origen:
                consulta = consulta.where(CreditGrant.origen == origen)
            return list((await session.execute(consulta)).scalars())


async def _notificaciones(tenant_id: uuid.UUID, event_key: str) -> list[Any]:
    from core.db.models import Notification
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id):
        async with get_session() as session:
            return list((await session.execute(select(Notification).where(Notification.event_key == event_key))).scalars())


async def _auditoria(tenant_id: uuid.UUID, accion: str) -> list[Any]:
    from core.db.models import AuditLog
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id):
        async with get_session() as session:
            return list((await session.execute(select(AuditLog).where(AuditLog.action == accion))).scalars())


async def _sql(tenant_id: uuid.UUID | None, sentencia: str, **params: Any) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    if tenant_id is None:
        async with get_session() as session:
            await session.execute(text(sentencia), params)
        return
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            await session.execute(text(sentencia), params)


def _vence(fila: Any, extra: timedelta = timedelta(seconds=1)) -> datetime:
    return fila.libera_en + extra


# ------------------------------------------------------------------ libera
async def test_ref08_libera_los_dos_abonos_una_sola_vez_con_aviso_y_rastro(vendedor) -> None:
    from core.referrals import liberacion

    referidor, referido, fila = await _en_espera()
    ahora = _vence(fila)
    assert await liberacion.liberar(ahora) == {"otorgado": 1, "regalo_entregado": 1}

    final = await _fila(referidor, referido)
    assert (final.estado, final.regalo_referido_estado) == ("otorgado", "entregado")
    assert final.otorgado_en is not None and final.intentos_liberacion == 0
    [abono_referidor] = await _abonos(referidor, f"referral:{fila.id}:referidor")
    [abono_referido] = await _abonos(referido, f"referral:{fila.id}:referido")
    assert (int(abono_referidor.creditos), int(abono_referido.creditos)) == (3_000, 1_500)
    assert abono_referidor.vence_en is None and abono_referido.vence_en is None

    [aviso] = await _notificaciones(referidor, "core.referido_otorgado")
    assert aviso.category == "cobros" and aviso.target["id"] == str(fila.id)
    assert str(referido) not in f"{aviso.title} {aviso.body} {aviso.data} {aviso.target} {aviso.dedupe_key}"
    [bienvenida] = await _notificaciones(referido, "core.regalo_de_bienvenida")
    assert bienvenida.target is None
    assert str(referidor) not in f"{bienvenida.title} {bienvenida.body} {bienvenida.data}"
    assert str(fila.id) not in f"{bienvenida.title} {bienvenida.body} {bienvenida.data}"
    [rastro_referidor] = await _auditoria(referidor, "referido_otorgado")
    [rastro_referido] = await _auditoria(referido, "regalo_de_bienvenida")
    assert str(referido) not in f"{rastro_referidor.input} {rastro_referidor.output}"
    assert str(referidor) not in f"{rastro_referido.input} {rastro_referido.output}"

    # Repetir la corrida, aun mucho después, no vuelve a abonar ni a avisar.
    assert await liberacion.liberar(ahora + timedelta(days=40)) == {}
    assert await liberacion.regalo_referido(ahora + timedelta(days=40)) == {}
    assert len(await _abonos(referidor, f"referral:{fila.id}:referidor")) == 1
    assert len(await _abonos(referido, f"referral:{fila.id}:referido")) == 1
    assert len(await _notificaciones(referidor, "core.referido_otorgado")) == 1


async def test_ref08_antes_de_la_fecha_y_con_el_programa_apagado_no_se_toca_nada(vendedor) -> None:
    from core.referrals import liberacion, programa

    referidor, referido, fila = await _en_espera()
    assert await liberacion.liberar(fila.libera_en - timedelta(hours=1)) == {}
    await programa.fijar_activo(vendedor, encender=False, motivo="apagar", por="test")
    assert await liberacion.liberar(_vence(fila)) == {"programa_apagado": 1}
    assert await liberacion.regalo_referido(_vence(fila)) == {"programa_apagado": 1}
    assert await liberacion.recalificar(_vence(fila)) == {"programa_apagado": 1}
    final = await _fila(referidor, referido)
    assert final.estado == "en_espera" and final.intentos_liberacion == 0 and await _abonos(referidor) == []
    # Al volver a encender, sigue donde estaba.
    await programa.fijar_activo(vendedor, encender=True, motivo="encender", por="test")
    assert (await liberacion.liberar(_vence(fila)))["otorgado"] == 1


async def test_ref08_referido_suspendido_o_eliminado_o_pago_caido_anula_sin_abonar(vendedor) -> None:
    from core.referrals import liberacion

    casos = {
        "referido_suspendido": ("update tenants set status = 'suspended' where id = :t", None),
        "referido_eliminado": ("update tenants set deleted_at = now() where id = :t", None),
        "pago_no_vigente": ("update subscription_payments set status = 'rechazado' where id = :p", "pago"),
    }
    for motivo, (sentencia, _) in casos.items():
        referidor, referido, fila = await _en_espera()
        await _sql(None if "tenants" in sentencia else referido, sentencia, t=referido, p=fila.pago_id)
        assert await liberacion.liberar(_vence(fila)) == {"anulado": 1}
        final = await _fila(referidor, referido)
        assert (final.estado, final.motivo_codigo) == ("anulado", motivo) and final.anulado_en is not None
        assert await _abonos(referidor) == [] and await _abonos(referido) == []
        assert len(await _auditoria(referidor, "referido_anulado")) >= 1


async def test_ref08_una_cancelacion_con_el_periodo_pagado_no_anula(vendedor) -> None:
    from core.referrals import liberacion

    _, referido, fila = await _en_espera()
    await _sql(referido, "update tenant_subscriptions set status = 'cancelled', canceled_at = now() where tenant_id = :t", t=referido)
    assert (await liberacion.liberar(_vence(fila)))["otorgado"] == 1


# ------------------------------------------------------------------ referidor sin ciclo o suspendido
async def test_ref08_referidor_sin_ciclo_espera_reintenta_a_diario_y_a_los_90_dias_se_anula(vendedor, monkeypatch) -> None:
    from core.referrals import liberacion

    referidor, referido, fila = await _en_espera()
    real = liberacion.acreditar_bonificacion_unica

    async def sin_ciclo(session, tenant_id, *args: Any, **kwargs: Any) -> str:
        # `period_start` es NOT NULL: el negocio sin ciclo solo existe para el adaptador. Solo el referidor lo sufre.
        return "sin_ciclo" if tenant_id == referidor else await real(session, tenant_id, *args, **kwargs)

    monkeypatch.setattr(liberacion, "acreditar_bonificacion_unica", sin_ciclo)
    ahora = _vence(fila)

    assert await liberacion.liberar(ahora) == {"sin_ciclo": 1}
    esperando = await _fila(referidor, referido)
    assert (esperando.estado, esperando.ultimo_motivo_espera, esperando.intentos_liberacion) == ("en_espera", "sin_ciclo", 1)
    # La misma hora no cuenta otro intento; al día siguiente sí. (El reloj de la prueba es virtual: se alinea `updated_at`.)
    await _sql(referidor, "update referrals set updated_at = :a where id = :i", a=ahora, i=fila.id)
    assert await liberacion.liberar(ahora) == {"reintento_pendiente": 1}
    assert await liberacion.liberar(ahora + timedelta(days=1)) == {"sin_ciclo": 1}
    assert (await _fila(referidor, referido)).intentos_liberacion == 2
    assert await _abonos(referidor) == [] and await _abonos(referido) == []

    assert await liberacion.liberar(_vence(fila, timedelta(days=90, seconds=1))) == {"anulado": 1}
    final = await _fila(referidor, referido)
    assert (final.estado, final.motivo_codigo) == ("anulado", "referidor_sin_ciclo")
    # El regalo del referido depende del referidor: anulado, no recibe nada.
    assert await liberacion.regalo_referido(_vence(fila, timedelta(days=91))) == {}
    assert await _abonos(referido) == []


async def test_ref08_referidor_suspendido_espera_y_al_reactivarse_se_libera(vendedor) -> None:
    from core.referrals import liberacion

    referidor, referido, fila = await _en_espera()
    await _sql(None, "update tenants set status = 'suspended' where id = :t", t=referidor)
    ahora = _vence(fila)
    assert await liberacion.liberar(ahora) == {"referidor_suspendido": 1}
    assert (await _fila(referidor, referido)).ultimo_motivo_espera == "referidor_suspendido"

    await _sql(None, "update tenants set status = 'active' where id = :t", t=referidor)
    assert (await liberacion.liberar(ahora + timedelta(days=1)))["otorgado"] == 1


# ------------------------------------------------------------------ topes
async def test_ref08_tope_de_otorgados_del_referidor_espera_al_mes_siguiente(vendedor) -> None:
    from core.referrals import liberacion, programa

    await programa.actualizar(vendedor, {"tope_otorgados_mes_referidor": 1}, por="test")
    referidor, primero, fila_1 = await _en_espera()
    _, segundo, fila_2 = await _en_espera(referidor)
    ahora = max(_vence(fila_1), _vence(fila_2))

    resumen = await liberacion.liberar(ahora)
    assert resumen["otorgado"] == 1 and resumen["tope_mensual"] == 1
    estados = {(await _fila(referidor, r)).estado for r in (primero, segundo)}
    assert estados == {"otorgado", "en_espera"}
    esperando = next(f for f in (await _fila(referidor, primero), await _fila(referidor, segundo)) if f.estado == "en_espera")
    assert esperando.ultimo_motivo_espera == "tope_mensual" and esperando.motivo_codigo is None  # no es un rechazo

    # Más de 90 días en tope no anula: el tope nunca anula. En el mes siguiente se libera.
    siguiente = (ahora.replace(day=1) + timedelta(days=32)).replace(day=1) + timedelta(days=1)
    assert (await liberacion.liberar(siguiente))["otorgado"] == 1
    assert (await _fila(referidor, primero)).estado == (await _fila(referidor, segundo)).estado == "otorgado"


async def test_ref08_tope_de_creditos_del_referidor_y_del_programa(vendedor) -> None:
    from core.referrals import liberacion, programa

    # Empresarial: 18.000 al referidor y 6.000 al referido. Con 18.000 de tope mensual, el segundo no cabe.
    referidor, uno, fila_1 = await _en_espera(plan="empresarial")
    _, dos, fila_2 = await _en_espera(referidor, plan="empresarial")
    otro_referidor, tres, fila_3 = await _en_espera(plan="empresarial")
    ahora = max(_vence(f) for f in (fila_1, fila_2, fila_3))
    # El tope del programa cuenta todo lo otorgado del mes en la base: se fija relativo a lo que ya hay.
    from core.db.session import get_session

    async with get_session() as session:
        previo = (
            await session.execute(
                text("select referral_creditos_otorgados_mes(:d)"), {"d": datetime(ahora.year, ahora.month, 1, tzinfo=UTC)}
            )
        ).scalar_one()
    await programa.actualizar(
        vendedor, {"tope_creditos_mes_referidor": 18_000, "tope_creditos_mes_programa": int(previo) + 24_000}, por="test"
    )

    await liberacion.liberar(ahora)
    filas = [await _fila(referidor, uno), await _fila(referidor, dos), await _fila(otro_referidor, tres)]
    assert sorted(f.estado for f in filas) == ["en_espera", "en_espera", "otorgado"]
    motivos = {f.ultimo_motivo_espera for f in filas if f.estado == "en_espera"}
    assert motivos <= {"tope_mensual", "tope_programa"} and motivos
    assert len(await _abonos(referidor)) + len(await _abonos(otro_referidor)) == 1


# ------------------------------------------------------------------ falla entre los dos abonos
async def test_ref08_si_falla_el_regalo_el_cron_lo_reintenta_y_entra_una_sola_vez(vendedor, monkeypatch) -> None:
    from core.referrals import liberacion

    referidor, referido, fila = await _en_espera()
    ahora = _vence(fila)
    real = liberacion._transaccion_b

    async def rota(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("caída entre los dos abonos")

    monkeypatch.setattr(liberacion, "_transaccion_b", rota)
    assert await liberacion.liberar(ahora) == {"otorgado": 1, "regalo_fallido": 1}
    parcial = await _fila(referidor, referido)
    assert (parcial.estado, parcial.regalo_referido_estado) == ("otorgado", "pendiente")
    assert len(await _abonos(referidor)) == 1 and await _abonos(referido) == []

    monkeypatch.setattr(liberacion, "_transaccion_b", real)
    assert await liberacion.regalo_referido(ahora) == {"regalo_entregado": 1}
    assert (await _fila(referidor, referido)).regalo_referido_estado == "entregado"
    assert len(await _abonos(referido, f"referral:{fila.id}:referido")) == 1
    assert await liberacion.regalo_referido(ahora) == {}


async def test_ref08_el_regalo_ya_abonado_no_se_repite_aunque_el_reintento_caiga_en_otro_ciclo(vendedor, monkeypatch) -> None:
    from core.referrals import liberacion

    referidor, referido, fila = await _en_espera()
    ahora = _vence(fila)
    real = liberacion._transaccion_c

    async def rota(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("cayó entre B y C")

    monkeypatch.setattr(liberacion, "_transaccion_c", rota)
    assert (await liberacion.liberar(ahora))["regalo_fallido"] == 1
    assert (await _fila(referidor, referido)).regalo_referido_estado == "pendiente"
    assert len(await _abonos(referido, f"referral:{fila.id}:referido")) == 1

    # El reintento llega en otro ciclo del referido (la unicidad de `credit_grants` incluye el ciclo): sin la búsqueda por
    # `origen` en cualquier ciclo, entraría un segundo abono.
    monkeypatch.setattr(liberacion, "_transaccion_c", real)
    assert await liberacion.regalo_referido(ahora + timedelta(days=75)) == {"regalo_entregado": 1}
    assert (await _fila(referidor, referido)).regalo_referido_estado == "entregado"
    assert len(await _abonos(referido, f"referral:{fila.id}:referido")) == 1


async def test_ref08_un_referido_que_ya_no_existe_deja_el_regalo_omitido(vendedor, monkeypatch) -> None:
    from core.referrals import liberacion

    referidor, referido, fila = await _en_espera()
    ahora = _vence(fila)
    real = liberacion._transaccion_b

    async def diferido(*a: Any, **k: Any) -> str:
        raise RuntimeError("el regalo queda pendiente")

    monkeypatch.setattr(liberacion, "_transaccion_b", diferido)
    assert (await liberacion.liberar(ahora))["regalo_fallido"] == 1
    monkeypatch.setattr(liberacion, "_transaccion_b", real)
    await _sql(None, "update tenants set deleted_at = now() where id = :t", t=referido)  # se elimina el negocio referido
    assert await liberacion.regalo_referido(ahora) == {"regalo_omitido": 1}
    final = await _fila(referidor, referido)
    assert (final.estado, final.regalo_referido_estado) == ("otorgado", "omitido")
    assert await _abonos(referido) == []


async def test_ref08_un_abono_previo_con_la_fila_en_espera_deshace_todo_y_alerta(vendedor, monkeypatch) -> None:
    from core.billing.periodos import ventana_mensual
    from core.db.models import CreditGrant, TenantSubscription
    from core.db.session import get_session
    from core.referrals import liberacion
    from core.shared import alerts
    from core.shared.tenant import tenant_scope

    referidor, referido, fila = await _en_espera()
    ahora = _vence(fila)
    async with tenant_scope(referidor):
        async with get_session() as session:
            sub = (await session.execute(select(TenantSubscription).where(TenantSubscription.tenant_id == referidor))).scalar_one()
            ciclo_viejo, _ = ventana_mensual(sub.period_start, sub.dia_ancla, ahora - timedelta(days=90))
            session.add(
                CreditGrant(tenant_id=referidor, ciclo=ciclo_viejo, tipo="bonificacion", creditos=3_000, origen=f"referral:{fila.id}:referidor")
            )
    alertas: list[tuple[str, str]] = []

    async def capturar(titulo: str, detalle: str, severity: str = "warning") -> None:
        alertas.append((severity, titulo))

    monkeypatch.setattr(alerts, "send_alert", capturar)
    assert await liberacion.liberar(ahora) == {"inconsistentes": 1}
    assert alertas == [("critical", "Referido con el abono inconsistente")]
    final = await _fila(referidor, referido)
    assert final.estado == "en_espera" and final.otorgado_en is None
    assert len(await _abonos(referidor, f"referral:{fila.id}:referidor")) == 1  # el viejo, sin uno nuevo
    assert await _abonos(referido) == [] and await _notificaciones(referidor, "core.referido_otorgado") == []


# ------------------------------------------------------------------ concurrencia
async def test_ref08_dos_corridas_a_la_vez_abonan_una_sola_vez(vendedor) -> None:
    from core.referrals import liberacion

    referidor, referido, fila = await _en_espera()
    ahora = _vence(fila)
    resultados = await asyncio.gather(*(liberacion.liberar(ahora) for _ in range(4)))
    assert sum(r.get("otorgado", 0) for r in resultados) == 1
    assert len(await _abonos(referidor, f"referral:{fila.id}:referidor")) == 1
    assert len(await _abonos(referido, f"referral:{fila.id}:referido")) == 1
    assert (await _fila(referidor, referido)).regalo_referido_estado == "entregado"


async def test_ref08_la_liberacion_y_una_anulacion_a_la_vez_nunca_dejan_abono_y_anulado(vendedor) -> None:
    from core.referrals import liberacion

    referidor, referido, fila = await _en_espera()
    ahora = _vence(fila)
    await asyncio.gather(
        liberacion.liberar(ahora),
        liberacion._anular_fila(referidor, fila.id, "anulado_por_el_master", ahora, desde="en_espera"),
    )
    final = await _fila(referidor, referido)
    abonos = len(await _abonos(referidor, f"referral:{fila.id}:referidor"))
    assert (final.estado, abonos) in {("otorgado", 1), ("anulado", 0)}, (final.estado, abonos)


async def test_ref08_con_la_serie_ocupada_la_corrida_se_omite(vendedor) -> None:
    from core.referrals import liberacion

    referidor, referido, fila = await _en_espera()
    async with liberacion._en_serie() as mio:
        assert mio is True
        assert await liberacion.liberar(_vence(fila)) == {"serie_ocupada": 1}
        assert await liberacion.regalo_referido(_vence(fila)) == {"serie_ocupada": 1}
        assert await liberacion.recalificar(_vence(fila)) == {"serie_ocupada": 1}
    assert (await _fila(referidor, referido)).estado == "en_espera"
    assert (await liberacion.liberar(_vence(fila)))["otorgado"] == 1  # liberado el candado, corre


# ------------------------------------------------------------------ recalificar
async def test_ref08_recalificar_califica_un_pago_sin_evento_y_vence_al_que_no_pago(vendedor) -> None:
    from core.referrals import liberacion

    referidor, referido = await _negocio(), await _negocio()
    await _alta(referido, await _codigo(referidor))
    assert (await _fila(referidor, referido)).estado == "atribuido"
    await _pagar(referido, "premium")  # el evento de pago se perdió: nadie llamó al consumidor
    assert (await liberacion.recalificar())["en_espera"] == 1
    fila = await _fila(referidor, referido)
    assert (fila.estado, fila.recompensa_referidor, fila.recompensa_referido) == ("en_espera", 7_000, 3_000)
    assert await liberacion.recalificar() == {}

    otro_referido = await _negocio()
    await _alta(otro_referido, await _codigo(referidor))
    creado = (await _fila(referidor, otro_referido)).created_at
    assert await liberacion.recalificar(creado + timedelta(days=179)) == {}
    assert (await liberacion.recalificar(creado + timedelta(days=181)))["anulado"] >= 1
    vencido = await _fila(referidor, otro_referido)
    assert (vencido.estado, vencido.motivo_codigo) == ("anulado", "sin_pago_en_vigencia")


async def test_ref08_un_pago_que_no_califica_no_deja_al_atribuido_para_siempre(vendedor) -> None:
    from core.referrals import liberacion

    referidor, referido = await _negocio(), await _negocio()
    await _alta(referido, await _codigo(referidor))
    await _pagar(referido, "basic")
    await _sql(referido, "update subscription_payments set provider = 'plataforma' where tenant_id = :t", t=referido)  # manual del master
    creado = (await _fila(referidor, referido)).created_at
    assert await liberacion.recalificar(creado + timedelta(days=10)) == {"sin_pago": 1}
    assert (await _fila(referidor, referido)).estado == "atribuido"
    assert await liberacion.recalificar(creado + timedelta(days=181)) == {"anulado": 1}
    assert (await _fila(referidor, referido)).motivo_codigo == "sin_pago_en_vigencia"


# ------------------------------------------------------------------ aislamiento
async def test_ref08_el_referido_no_ve_la_fila_del_referidor_ni_los_abonos_de_otros(vendedor) -> None:
    from core.db.models import Referral
    from core.db.session import get_session
    from core.referrals import liberacion
    from core.shared.tenant import tenant_scope

    referidor, referido, fila = await _en_espera()
    ajeno = await _negocio()
    await liberacion.liberar(_vence(fila))
    async with tenant_scope(referido):
        async with get_session() as session:
            assert (await session.execute(select(func.count()).select_from(Referral))).scalar_one() == 0
    assert await _abonos(ajeno) == [] and await _notificaciones(ajeno, "core.regalo_de_bienvenida") == []
    assert [a.origen for a in await _abonos(referido)] == [f"referral:{fila.id}:referido"]
    assert [a.origen for a in await _abonos(referidor)] == [f"referral:{fila.id}:referidor"]
    # Nadie reescribe un otorgado desde otro scope.
    async with tenant_scope(ajeno):
        async with get_session() as session:
            hecho = await session.execute(update(Referral).where(Referral.id == fila.id).values(intentos_liberacion=9))
            assert hecho.rowcount == 0
