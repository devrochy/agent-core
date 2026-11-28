"""HU-REF-09 (SPEC-55, ADR-0214 §10) · reversa del pago de plan, anulación del master y alerta tras otorgar.

Contra Postgres real, con el `apply_payment` de verdad (pago de proveedor `wompi` con link) y los consumidores del outbox:

- un pago de plan `aprobado` que llega `rechazado` queda `aprobado` y con `revertido_en`; un reenvío no repite el evento;
- en espera: `anulado` (`pago_revertido`) con aviso y rastro; antes de calificar: `anulado` sin aviso (nunca se le avisó);
- una reversa anterior al nacimiento no se pierde: el pago revertido no califica;
- otro pago del mismo negocio no anula la fila; con otro pago que sí cuenta, un atribuido sigue vivo;
- ya otorgado: nada se deshace, marca de revisión y alerta crítica UNA vez, aunque el evento se repita;
- el cron de liberación lee `revertido_en` aunque el evento se haya perdido;
- el master anula (200, auditoría con motivo, aviso solo si ya calificó), 403 al que no es master, 404 al id que no existe,
  409 `ya_otorgado`; la bandeja pagina, filtra y marca la revisión pendiente.
"""

# ruff: noqa: F811  (los fixtures importados de la liberación se piden por nombre en cada prueba)
from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from _api_helpers import api_headers
from sqlalchemy import func, select, text

# Mismo armado que la liberación (HU-REF-08): vendedor con el programa encendido, limpieza de lo que otras pruebas dejaron
# vivo (el cron es global) y los helpers de negocio, alta, abonos, avisos y auditoría.
from test_referidos_liberacion import (  # noqa: F401  (los fixtures se registran al importarlos)
    _abonos,
    _alta,
    _auditoria,
    _codigo,
    _fila,
    _negocio,
    _notificaciones,
    _sin_otorgados_al_terminar,
    _sin_trabajo_ajeno,
    _sql,
    _vence,
    vendedor,
)

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

BASE = "/api/v1/admin/platform/referidos"
PASSWORD = "clave-segura-123"
MARCA = "pago_revertido_tras_otorgar"


@pytest.fixture
def alertas(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    enviadas: list[dict[str, str]] = []

    async def alerta(title: str, detail: str, severity: str = "warning") -> None:
        enviadas.append({"title": title, "detail": detail, "severity": severity})

    monkeypatch.setattr("core.shared.alerts.send_alert", alerta)
    return enviadas


# ------------------------------------------------------------------ armado
async def _pagar_wompi(tid: uuid.UUID, plan: str = "basic", monto: int = 99_000) -> Any:
    """Un pago de plan APROBADO de un link de Wompi, como lo deja el webhook (sin pasar por la puerta de `aplicar_pago`:
    cada test decide cuándo se evalúa la calificación)."""
    from core.db.models import SubscriptionPayment, TenantSubscription
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            sub = (
                await session.execute(
                    select(TenantSubscription).where(TenantSubscription.tenant_id == tid)
                )
            ).scalar_one()
            pago = SubscriptionPayment(
                tenant_id=tid,
                subscription_id=sub.id,
                plan_id=plan,
                amount_cop=monto,
                provider="wompi",
                provider_reference=f"ck-{uuid.uuid4().hex[:12]}",
                provider_transaction_id=f"tx-{uuid.uuid4().hex[:12]}",
                checkout_url="https://checkout.test/pago",
                status="aprobado",
                concepto="plan",
                paid_at=datetime.now(UTC),
            )
            session.add(pago)
            await session.flush()
            await session.refresh(pago)
            return pago


async def _pago(tid: uuid.UUID, pago_id: uuid.UUID) -> Any:
    from core.db.models import SubscriptionPayment
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            return (
                await session.execute(
                    select(SubscriptionPayment).where(SubscriptionPayment.id == pago_id)
                )
            ).scalar_one()


async def _revertir(referido: uuid.UUID, pago: Any, *, transaction_id: str | None = "firmado") -> bool:
    """Lo que hace el webhook cuando Wompi anula (VOIDED → `rechazado`) una transacción ya aprobada: llega con el
    `transaction.id` firmado de la que aprobó el pago. `transaction_id=None` usa el de otro intento."""
    from core.billing.checkout import apply_payment

    return await apply_payment(
        provider_reference=pago.provider_reference,
        status="rechazado",
        amount_in_cents=None,
        tenant_id=referido,
        transaction_id=pago.provider_transaction_id if transaction_id == "firmado" else (transaction_id or "tx-otro-intento"),
    )


async def _eventos_de_reversa(referido: uuid.UUID, pago_id: uuid.UUID) -> list[Any]:
    from core.db.models import DomainEvent
    from core.db.session import get_session
    from core.shared.events import ON_PLAN_PAYMENT_REVERSED
    from core.shared.tenant import tenant_scope

    async with tenant_scope(referido):
        async with get_session() as session:
            return list(
                (
                    await session.execute(
                        select(DomainEvent).where(
                            DomainEvent.topic == ON_PLAN_PAYMENT_REVERSED,
                            DomainEvent.dedupe_key == f"plan_reversed:{pago_id}",
                        )
                    )
                ).scalars()
            )


async def _consumir(referido: uuid.UUID, pago_id: uuid.UUID) -> None:
    """El outbox entrega el evento al consumidor bajo el `tenant_scope` del negocio del evento (el referido)."""
    from core.referrals.consumidores import on_plan_payment_reversed
    from core.shared.tenant import tenant_scope

    async with tenant_scope(referido):
        await on_plan_payment_reversed(payment_id=str(pago_id), tenant_id=str(referido))


async def _en_espera_wompi() -> tuple[uuid.UUID, uuid.UUID, Any, Any]:
    """(referidor, referido, fila `en_espera`, pago que la calificó). El pago es de Wompi y existe ANTES del alta."""
    referidor, referido = await _negocio(), await _negocio()
    pago = await _pagar_wompi(referido)
    await _alta(referido, await _codigo(referidor))
    fila = await _fila(referidor, referido)
    assert fila.estado == "en_espera" and fila.pago_id == pago.id, fila.estado
    return referidor, referido, fila, pago


async def _atribuido(referidor: uuid.UUID | None = None) -> tuple[uuid.UUID, uuid.UUID, Any]:
    referidor = referidor or await _negocio()
    referido = await _negocio()
    await _alta(referido, await _codigo(referidor))
    fila = await _fila(referidor, referido)
    assert fila.estado == "atribuido"
    return referidor, referido, fila


async def _otorgado(alertas_) -> tuple[uuid.UUID, uuid.UUID, Any, Any]:
    from core.referrals import liberacion

    referidor, referido, fila, pago = await _en_espera_wompi()
    assert (await liberacion.liberar(_vence(fila)))["otorgado"] == 1
    assert (await _fila(referidor, referido)).estado == "otorgado"
    return referidor, referido, fila, pago


# ------------------------------------------------------------------ apply_payment
async def test_ref09_un_pago_de_plan_revertido_queda_aprobado_con_revertido_en_y_emite_el_evento_una_vez() -> (
    None
):
    referido = await _negocio()
    pago = await _pagar_wompi(referido)

    assert await _revertir(referido, pago) is False
    despues = await _pago(referido, pago.id)
    assert (despues.status, despues.revertido_en is not None) == ("aprobado", True)
    [evento] = await _eventos_de_reversa(referido, pago.id)
    assert set(evento.payload) - {"tenant_id", "occurred_at"} == {
        "payment_id",
        "plan_id",
        "referencia",
        "provider",
    }  # sin datos personales
    primero = despues.revertido_en

    # El webhook se reenvía: nada cambia y no hay segundo evento.
    assert await _revertir(referido, pago) is False
    assert (await _pago(referido, pago.id)).revertido_en == primero
    assert len(await _eventos_de_reversa(referido, pago.id)) == 1


async def test_ref09_un_rechazo_de_un_pago_pendiente_o_una_aprobacion_no_marcan_reversa() -> None:
    from core.billing.checkout import apply_payment

    referido = await _negocio()
    pago = await _pagar_wompi(referido)
    # Una aprobación repetida de un pago ya aprobado es idempotente: no es una reversa.
    assert (
        await apply_payment(
            provider_reference=pago.provider_reference,
            status="aprobado",
            amount_in_cents=9_900_000,
            tenant_id=referido,
            transaction_id=pago.provider_transaction_id,
        )
        is False
    )
    assert (await _pago(referido, pago.id)).revertido_en is None
    assert await _eventos_de_reversa(referido, pago.id) == []


# ------------------------------------------------------------------ reversa en cada estado
async def test_ref09_reversa_en_la_espera_anula_avisa_audita_y_el_replay_no_repite_nada(
    vendedor,
) -> None:
    referidor, referido, fila, pago = await _en_espera_wompi()
    assert await _revertir(referido, pago) is False
    await _consumir(referido, pago.id)

    final = await _fila(referidor, referido)
    assert (final.estado, final.motivo_codigo, final.anulado_en is not None) == (
        "anulado",
        "pago_revertido",
        True,
    )
    assert "pago_revertido" not in (
        final.motivo_publico or ""
    )  # el texto público nunca dice qué señal saltó
    [aviso] = await _notificaciones(referidor, "core.referido_anulado")
    assert aviso.target["id"] == str(fila.id)
    assert (
        str(referido)
        not in f"{aviso.title} {aviso.body} {aviso.data} {aviso.target} {aviso.dedupe_key}"
    )
    [rastro] = await _auditoria(referidor, "referido_anulado")
    assert (rastro.actor, rastro.input["desde"], rastro.input["pago_id"]) == (
        "referidos",
        "en_espera",
        str(pago.id),
    )
    assert await _abonos(referidor) == [] and await _abonos(referido) == []

    # Replay del consumidor y del webhook: la fila ya está resuelta y no hay segundo aviso ni segundo rastro.
    await _consumir(referido, pago.id)
    await _revertir(referido, pago)
    assert len(await _notificaciones(referidor, "core.referido_anulado")) == 1
    assert len(await _auditoria(referidor, "referido_anulado")) == 1
    assert (await _fila(referidor, referido)).estado == "anulado"


async def test_ref09_un_atribuido_cuyo_unico_pago_se_revierte_se_anula_sin_avisar(vendedor) -> None:
    referidor, referido, _ = await _atribuido()
    pago = await _pagar_wompi(referido)  # pagó, pero el evento de pago aún no calificó la fila
    await _revertir(referido, pago)
    await _consumir(referido, pago.id)

    final = await _fila(referidor, referido)
    assert (final.estado, final.motivo_codigo) == ("anulado", "pago_revertido")
    assert (
        await _notificaciones(referidor, "core.referido_anulado") == []
    )  # nunca se le avisó la calificación
    [rastro] = await _auditoria(referidor, "referido_anulado")
    assert rastro.input["desde"] == "atribuido"


async def test_ref09_un_atribuido_con_otro_pago_que_cuenta_sigue_vivo(vendedor) -> None:
    from core.referrals.consumidores import aplicar_reversa

    referidor, referido, fila = await _atribuido()
    revertido, bueno = await _pagar_wompi(referido), await _pagar_wompi(referido)
    await _revertir(referido, revertido)
    assert await aplicar_reversa(fila.id, referidor, referido, revertido.id) == "sigue_atribuido"
    assert (await _fila(referidor, referido)).estado == "atribuido"
    # Y el pago que queda es el que califica: el revertido no cuenta aunque sea el más viejo.
    from core.referrals.consumidores import evaluar_calificacion

    assert await evaluar_calificacion(fila.id, referidor) == "en_espera"
    assert (await _fila(referidor, referido)).pago_id == bueno.id


async def test_ref09_una_reversa_anterior_al_nacimiento_no_se_pierde_el_pago_revertido_no_califica(
    vendedor,
) -> None:
    referidor, referido = await _negocio(), await _negocio()
    pago = await _pagar_wompi(referido)
    await _revertir(referido, pago)
    await _consumir(referido, pago.id)  # no hay fila todavía: sale sin hacer nada
    await _alta(referido, await _codigo(referidor))

    fila = await _fila(referidor, referido)
    assert fila.estado == "atribuido"  # no calificó con un pago revertido
    from core.db.session import get_session

    async with get_session() as session:
        motivos = {
            f.motivo
            for f in (
                await session.execute(
                    text(
                        "select id, motivo from referral_trabajo_pendiente(:a, :c, 500) where id = :i"
                    ),
                    {"a": datetime.now(UTC), "c": datetime(2100, 1, 1, tzinfo=UTC), "i": fila.id},
                )
            ).all()
        }
    # La función del cron tampoco lo ve como «atribuido con pago»: solo puede vencer como «atribuido sin pago».
    assert motivos == {"atribuido_sin_pago"}


async def test_ref09_la_reversa_de_otro_pago_del_negocio_no_toca_la_fila_en_espera(
    vendedor,
) -> None:
    from core.referrals.consumidores import aplicar_reversa

    referidor, referido, fila, _ = await _en_espera_wompi()
    otro = await _pagar_wompi(referido)  # otro pago de plan, que no es el que calificó
    await _revertir(referido, otro)
    assert await aplicar_reversa(fila.id, referidor, referido, otro.id) == "otro_pago"
    assert (await _fila(referidor, referido)).estado == "en_espera"
    assert await _notificaciones(referidor, "core.referido_anulado") == []


async def test_ref09_reversa_tras_otorgar_no_deshace_nada_marca_y_alerta_una_sola_vez(
    vendedor, alertas
) -> None:
    referidor, referido, fila, pago = await _otorgado(alertas)
    abonos_antes = (len(await _abonos(referidor)), len(await _abonos(referido)))
    assert abonos_antes == (1, 1)

    await _revertir(referido, pago)
    await _consumir(referido, pago.id)

    final = await _fila(referidor, referido)
    assert (final.estado, final.ultimo_motivo_espera, final.motivo_codigo) == (
        "otorgado",
        MARCA,
        None,
    )
    assert (
        len(await _abonos(referidor)),
        len(await _abonos(referido)),
    ) == abonos_antes  # el saldo no cambia
    [alerta] = alertas
    assert alerta["severity"] == "critical" and str(fila.id) in alerta["detail"]
    [rastro] = await _auditoria(referidor, "referido_pago_revertido_tras_otorgar")
    assert rastro.input["pago_id"] == str(pago.id)

    # Replay: ni segunda alerta ni segundo rastro.
    await _consumir(referido, pago.id)
    assert len(alertas) == 1
    assert len(await _auditoria(referidor, "referido_pago_revertido_tras_otorgar")) == 1


async def test_ref09_el_rechazo_de_otro_intento_del_mismo_link_no_es_una_reversa(vendedor) -> None:
    """Wompi traduce DECLINED, ERROR y VOIDED al mismo `rechazado`: un rechazo tardío de un intento anterior (otro
    `transaction.id`) no puede revertir un pago que otro intento aprobó ni anular al referido."""
    referidor, referido, _, pago = await _en_espera_wompi()
    assert await _revertir(referido, pago, transaction_id=None) is False  # otro transaction.id
    assert await _revertir(referido, pago, transaction_id="") is False  # sin transaction.id
    assert (await _pago(referido, pago.id)).revertido_en is None
    assert await _eventos_de_reversa(referido, pago.id) == []
    assert (await _fila(referidor, referido)).estado == "en_espera"


async def _otorgado_con_regalo_pendiente(monkeypatch) -> tuple[uuid.UUID, uuid.UUID, Any, Any]:
    """Otorgado al referidor, con el regalo del referido sin entregar (la transacción B se cae)."""
    from core.referrals import liberacion

    referidor, referido, fila, pago = await _en_espera_wompi()

    async def rota(*_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("caída entre los dos abonos")

    real = liberacion._transaccion_b
    monkeypatch.setattr(liberacion, "_transaccion_b", rota)
    assert await liberacion.liberar(_vence(fila)) == {"otorgado": 1, "regalo_fallido": 1}
    monkeypatch.setattr(liberacion, "_transaccion_b", real)
    assert (await _fila(referidor, referido)).regalo_referido_estado == "pendiente"
    return referidor, referido, fila, pago


async def test_ref09_tras_otorgar_el_regalo_del_referido_que_no_salio_se_omite_y_el_cron_no_lo_entrega(vendedor, monkeypatch, alertas) -> None:
    from core.referrals import liberacion

    referidor, referido, fila, pago = await _otorgado_con_regalo_pendiente(monkeypatch)
    await _revertir(referido, pago)
    await _consumir(referido, pago.id)
    final = await _fila(referidor, referido)
    assert (final.estado, final.regalo_referido_estado, final.ultimo_motivo_espera) == ("otorgado", "omitido", MARCA)
    assert await liberacion.regalo_referido(_vence(fila, timedelta(days=1))) == {}
    assert await _abonos(referido) == []  # el negocio cuyo pago no llegó no recibe regalo
    assert len(await _abonos(referidor)) == 1  # y el abono del referidor no se deshace
    [rastro] = await _auditoria(referidor, "referido_pago_revertido_tras_otorgar")
    assert rastro.output["regalo_referido_estado_antes"] == "pendiente"


async def test_ref09_el_cron_no_entrega_el_regalo_si_el_pago_se_revirtio_aunque_el_evento_se_perdiera(vendedor, monkeypatch) -> None:
    from core.referrals import liberacion

    referidor, referido, fila, pago = await _otorgado_con_regalo_pendiente(monkeypatch)
    await _sql(referido, "update subscription_payments set revertido_en = now() where id = :p", p=pago.id)  # sin evento
    assert await liberacion.regalo_referido(_vence(fila, timedelta(days=1))) == {"regalo_omitido": 1}
    assert (await _fila(referidor, referido)).regalo_referido_estado == "omitido"
    assert await _abonos(referido) == []


async def test_ref09_toda_anulacion_de_un_referido_que_ya_calificó_avisa_al_referidor(vendedor) -> None:
    from core.referrals import liberacion

    referidor, referido, fila, _ = await _en_espera_wompi()
    await _sql(None, "update tenants set status = 'suspended' where id = :t", t=referido)
    assert (await liberacion.liberar(_vence(fila)))["anulado"] == 1
    assert (await _fila(referidor, referido)).motivo_codigo == "referido_suspendido"
    assert len(await _notificaciones(referidor, "core.referido_anulado")) == 1


# ------------------------------------------------------------------ cron de liberación
async def test_ref09_el_cron_respeta_revertido_en_aunque_el_evento_se_haya_perdido(
    vendedor,
) -> None:
    from core.referrals import liberacion

    referidor, referido, fila, pago = await _en_espera_wompi()
    # Sin pasar por `apply_payment`: el pago queda revertido y el evento nunca llega.
    await _sql(
        referido, "update subscription_payments set revertido_en = now() where id = :p", p=pago.id
    )

    assert await liberacion.liberar(_vence(fila)) == {"anulado": 1}
    final = await _fila(referidor, referido)
    assert (final.estado, final.motivo_codigo) == ("anulado", "pago_revertido")
    assert await _abonos(referidor) == [] and await _abonos(referido) == []
    assert (
        len(await _notificaciones(referidor, "core.referido_anulado")) == 1
    )  # ya se le había avisado que calificó


# ------------------------------------------------------------------ master
async def _owner_no_master(tenant_id: uuid.UUID, app_client) -> dict[str, str]:
    from core.admin.auth import hash_password
    from core.db.models import Admin, TenantUser
    from core.db.session import get_session

    email = f"owner-ref09-{uuid.uuid4().hex[:8]}@example.test"
    async with get_session() as session:
        admin = Admin(email=email, password_hash=hash_password(PASSWORD), role="colaborador")
        session.add(admin)
        await session.flush()
        session.add(TenantUser(tenant_id=tenant_id, admin_id=admin.id, role="owner"))
    return await api_headers(app_client, tenant_id, email=email, password=PASSWORD)


async def test_ref09_el_master_anula_con_motivo_audita_y_avisa_solo_si_ya_calificó(
    app_client, vendedor
) -> None:
    referidor, referido, fila, _ = await _en_espera_wompi()
    h = await api_headers(app_client, referidor)

    r = await app_client.post(
        f"{BASE}/{fila.id}/anular", json={"motivo": "Duplicado del equipo comercial"}, headers=h
    )
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert (cuerpo["estado"], cuerpo["motivo_codigo"], cuerpo["id"]) == (
        "anulado",
        "anulado_por_master",
        str(fila.id),
    )
    final = await _fila(referidor, referido)
    assert final.estado == "anulado" and "Duplicado" not in (final.motivo_publico or "")
    [rastro] = await _auditoria(referidor, "referido_anulado")
    assert (
        rastro.actor.startswith("admin:")
        and rastro.input["motivo"] == "Duplicado del equipo comercial"
    )
    assert len(await _notificaciones(referidor, "core.referido_anulado")) == 1

    # Idempotente por estado: anular lo ya anulado responde 200 y no escribe de nuevo.
    r2 = await app_client.post(f"{BASE}/{fila.id}/anular", json={"motivo": "otra vez"}, headers=h)
    assert r2.status_code == 200 and r2.json()["estado"] == "anulado"
    assert len(await _auditoria(referidor, "referido_anulado")) == 1

    # Un atribuido nunca recibió el aviso de calificación: se anula sin aviso.
    referidor2, _, atribuido = await _atribuido()
    r3 = await app_client.post(
        f"{BASE}/{atribuido.id}/anular", json={"motivo": "Prueba interna"}, headers=h
    )
    assert r3.status_code == 200 and r3.json()["estado"] == "anulado"
    assert await _notificaciones(referidor2, "core.referido_anulado") == []


async def test_ref09_anular_un_otorgado_es_409_y_no_cambia_nada(
    app_client, vendedor, alertas
) -> None:
    referidor, referido, fila, _ = await _otorgado(alertas)
    h = await api_headers(app_client, referidor)
    r = await app_client.post(f"{BASE}/{fila.id}/anular", json={"motivo": "ya se pagó"}, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "ya_otorgado"
    assert (await _fila(referidor, referido)).estado == "otorgado"
    assert len(await _abonos(referidor)) == 1


async def test_ref09_solo_el_master_anula_y_ve_la_bandeja_y_un_id_ajeno_es_404(
    app_client, vendedor
) -> None:
    referidor, referido, fila = await _atribuido()
    h_owner = await _owner_no_master(referidor, app_client)
    assert (
        await app_client.post(
            f"{BASE}/{fila.id}/anular", json={"motivo": "intento"}, headers=h_owner
        )
    ).status_code == 403
    assert (await app_client.get(BASE, headers=h_owner)).status_code == 403
    assert (await _fila(referidor, referido)).estado == "atribuido"

    h = await api_headers(app_client, referidor)
    assert (
        await app_client.post(
            f"{BASE}/{uuid.uuid4()}/anular", json={"motivo": "no existe"}, headers=h
        )
    ).status_code == 404
    assert (
        await app_client.post(f"{BASE}/{fila.id}/anular", json={"motivo": "x"}, headers=h)
    ).status_code == 422  # motivo muy corto
    assert (
        await app_client.post(f"{BASE}/{fila.id}/anular", json={}, headers=h)
    ).status_code == 422


async def test_ref09_la_bandeja_pagina_filtra_y_marca_el_pago_revertido(
    app_client, vendedor, alertas
) -> None:
    # El otorgado va primero: `liberar` es global y no debe encontrar otras esperas vencidas de esta prueba.
    referidor_o, referido_o, fila_o, pago_o = await _otorgado(alertas)
    referidor = await _negocio()
    _, _, a = await _atribuido(referidor)
    _, _, b = await _atribuido(referidor)
    (_, _, c, _) = await _en_espera_wompi()  # de otro referidor: el filtro por negocio lo deja fuera
    h = await api_headers(app_client, referidor)

    r = await app_client.get(BASE, params={"tenant_id": str(referidor), "limit": 1}, headers=h)
    assert r.status_code == 200, r.text
    pagina = r.json()
    assert [i["id"] for i in pagina["items"]] == [str(b.id)] and pagina[
        "next_cursor"
    ]  # el más reciente primero
    siguiente = (
        await app_client.get(
            BASE,
            params={"tenant_id": str(referidor), "limit": 1, "cursor": pagina["next_cursor"]},
            headers=h,
        )
    ).json()
    assert [i["id"] for i in siguiente["items"]] == [str(a.id)] and siguiente["next_cursor"] is None
    assert (
        await app_client.get(BASE, params={"cursor": "no-es-un-cursor"}, headers=h)
    ).status_code == 400

    item = pagina["items"][0]
    assert (
        item["estado"] == "atribuido"
        and item["referidor_id"] == str(referidor)
        and item["pago_revertido"] is False
    )
    assert {
        "email",
        "telefono",
        "phone",
        "documento",
        "codigo",
        "pago_id",
        "alta_referencia",
    }.isdisjoint(item)

    solo_en_espera = (
        await app_client.get(
            BASE, params={"estado": "en_espera", "tenant_id": str(c.tenant_id)}, headers=h
        )
    ).json()
    assert [i["id"] for i in solo_en_espera["items"]] == [str(c.id)]

    # Un otorgado cuyo pago se revirtió sale marcado para revisión.
    await _revertir(referido_o, pago_o)
    await _consumir(referido_o, pago_o.id)
    otorgado = (
        await app_client.get(
            BASE, params={"estado": "otorgado", "tenant_id": str(referidor_o)}, headers=h
        )
    ).json()
    assert [(i["id"], i["pago_revertido"]) for i in otorgado["items"]] == [
        (str(fila_o.id), True)
    ]


async def test_ref09_cada_anulacion_deja_un_solo_estado_aunque_el_master_y_la_reversa_lleguen_a_la_vez(
    app_client, vendedor
) -> None:
    import asyncio

    referidor, referido, fila, pago = await _en_espera_wompi()
    h = await api_headers(app_client, referidor)
    await _revertir(referido, pago)
    r, _ = await asyncio.gather(
        app_client.post(
            f"{BASE}/{fila.id}/anular", json={"motivo": "carrera con la reversa"}, headers=h
        ),
        _consumir(referido, pago.id),
    )
    assert r.status_code == 200
    assert (await _fila(referidor, referido)).estado == "anulado"
    assert (
        len(await _auditoria(referidor, "referido_anulado")) == 1
    )  # una sola anulación ganó la fila
    assert (await _sql_count_anulados(referidor, fila.id)) == 1


async def _sql_count_anulados(referidor: uuid.UUID, referral_id: uuid.UUID) -> int:
    from core.db.models import Referral
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(referidor):
        async with get_session() as session:
            return int(
                (
                    await session.execute(
                        select(func.count()).where(
                            Referral.id == referral_id, Referral.estado == "anulado"
                        )
                    )
                ).scalar_one()
            )
