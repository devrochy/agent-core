"""HU-REF-07 (SPEC-55, ADR-0214 §5 y §8) · nacimiento y calificación de un referido contra Postgres real.

- el alta con un código válido da a luz la fila `atribuido` bajo el scope del referidor (manual y automática);
- el primer pago de plan que cumple la califica (`en_espera`, congelados, una notificación y una auditoría), llegue
  primero el pago o el alta, y un reintento del mismo evento no duplica nada;
- el antiabuso rechaza con un motivo público genérico; el programa apagado, Free y el pago manual no califican;
- el referido no ve la fila del referidor ni se puede tocar una atribución bajo otro scope (RLS forzada).
"""

from __future__ import annotations

import asyncio
import os
import random
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update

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
        session.add(Tenant(id=vid, name="Vendedor Ref07", slug=f"ref07-{vid.hex[:8]}", status="active"))
    monkeypatch.setenv("PROVISIONING_SELLER_TENANTS", str(vid))
    get_settings.cache_clear()
    await programa.fijar_activo(vid, encender=True, motivo="prueba de HU-REF-07", por="test")
    yield vid
    get_settings.cache_clear()

@pytest.fixture(autouse=True)
async def _sin_datos_del_formulario():
    """Lo que dejan los tests de HU-REF-18 haría que la bajada de 0167 se negara en otros tests de migración."""
    from _referidos_limpieza import vaciar_formulario

    yield
    await vaciar_formulario()


async def _negocio(nombre: str | None = None) -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = f"ref07-{uuid.uuid4().hex[:8]}"
    tid, _ = await onboard_tenant(name=nombre or f"Ref07 {slug}", slug=slug, sembrar_ejemplos=False, plan="free")
    return tid


async def _codigo(referidor: uuid.UUID) -> str:
    from core.db.models import ReferralCode
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    codigo = "".join(random.choices(_ALFABETO, k=8))
    async with tenant_scope(referidor):
        async with get_session() as session:
            activo = (
                await session.execute(select(ReferralCode.codigo).where(ReferralCode.estado == "activo"))
            ).scalar_one_or_none()
            if activo is not None:  # a lo sumo un código activo por negocio
                return activo
            session.add(ReferralCode(tenant_id=referidor, codigo=codigo))
    return codigo


async def _cuenta(correo: str | None = None) -> uuid.UUID:
    from core.db.models import Admin
    from core.db.session import get_session

    admin = Admin(email=correo or f"ref07-{uuid.uuid4().hex[:10]}@example.com", password_hash="x", role="colaborador")
    async with get_session() as session:
        session.add(admin)
    return admin.id


async def _owner(tenant_id: uuid.UUID, admin_id: uuid.UUID) -> None:
    from core.db.models import TenantUser
    from core.db.session import get_session

    async with get_session() as session:
        session.add(TenantUser(tenant_id=tenant_id, admin_id=admin_id, role="owner"))


async def _pagar(tid: uuid.UUID, *, plan: str = "basic", provider: str = "asistente", mas_dias: int = 0) -> Any:
    from core.billing.periodos import periodo_de
    from core.billing.service import aplicar_pago_de_periodo
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    ahora = datetime.now(UTC) + timedelta(days=mas_dias)
    periodo = periodo_de(f"ref07-{tid.hex[:6]}", ahora, ahora.day, desde_cero=True)
    async with tenant_scope(tid):
        async with get_session() as s:
            return await aplicar_pago_de_periodo(
                s, tid, plan_id=plan, periodo=periodo, provider=provider,
                provider_reference=f"ref-{uuid.uuid4().hex[:8]}", now=ahora,
            )


async def _en(scope: uuid.UUID, coro_fn):
    from core.shared.tenant import tenant_scope

    async with tenant_scope(scope):
        return await coro_fn()


async def _alta_manual(referido: uuid.UUID, codigo: str | None, admin_id: uuid.UUID | None = None) -> None:
    from core.db.session import get_session
    from core.events.outbox import emit_domain
    from core.referrals.consumidores import on_negocio_completado
    from core.shared.events import ON_NEGOCIO_COMPLETADO
    from core.shared.tenant import tenant_scope

    datos = {"origen": "manual", "plan_id": "free", "codigo_referido": codigo, "admin_id": str(admin_id) if admin_id else None}
    async with tenant_scope(referido):  # la cuenta del alta se lee después del evento que quedó en el outbox
        async with get_session() as session:
            await emit_domain(
                session, tenant_id=referido, topic=ON_NEGOCIO_COMPLETADO, dedupe_key=f"negocio_completado:{referido}", payload=datos
            )
    await _en(referido, lambda: on_negocio_completado(**datos, tenant_id=str(referido)))


async def _pago_aplicado(referido: uuid.UUID) -> None:
    from core.referrals.consumidores import on_plan_payment_applied

    await _en(referido, lambda: on_plan_payment_applied(tenant_id=str(referido)))


async def _fila(referidor: uuid.UUID, referido: uuid.UUID) -> Any:
    from core.db.models import Referral
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(referidor):
        async with get_session() as session:
            return (await session.execute(select(Referral).where(Referral.referido_tenant_id == referido))).scalar_one_or_none()


async def _contar(referidor: uuid.UUID, modelo: Any, *condiciones: Any) -> int:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(referidor):
        async with get_session() as session:
            return (await session.execute(select(func.count()).select_from(modelo).where(*condiciones))).scalar_one()


async def _notificaciones(referidor: uuid.UUID) -> list[Any]:
    from core.db.models import Notification
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(referidor):
        async with get_session() as session:
            return list(
                (await session.execute(select(Notification).where(Notification.event_key == "core.referido_calificado"))).scalars()
            )


async def _auditoria(referidor: uuid.UUID, accion: str) -> list[Any]:
    from core.db.models import AuditLog
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(referidor):
        async with get_session() as session:
            return list((await session.execute(select(AuditLog).where(AuditLog.action == accion))).scalars())


# ------------------------------------------------------------------ nacimiento y orden de llegada
async def test_ref07_el_pago_llega_antes_que_el_alta_y_el_alta_califica_en_el_acto(vendedor) -> None:
    from core.referrals.programa import leer

    referidor, referido = await _negocio(), await _negocio("Panadería Secreta del Referido")
    codigo = await _codigo(referidor)
    assert (await _pagar(referido, plan="basic")).resultado == "aplicado"
    await _pago_aplicado(referido)  # el evento de pago corre antes de que exista la fila: no hace nada
    assert await _fila(referidor, referido) is None

    await _alta_manual(referido, f" {codigo.lower()[:4]}-{codigo.lower()[4:]} ")  # el master lo escribió a mano

    fila = await _fila(referidor, referido)
    assert fila is not None and fila.estado == "en_espera" and fila.via == "manual" and fila.codigo == codigo
    assert (fila.plan_id, fila.recompensa_referidor, fila.recompensa_referido, fila.espera_dias) == ("basic", 3_000, 1_500, 15)
    assert fila.config_version == (await leer(vendedor))["version"] and fila.pago_id is not None
    assert fila.calificado_en is not None and abs(fila.libera_en - fila.calificado_en - timedelta(days=15)) < timedelta(seconds=2)

    [aviso] = await _notificaciones(referidor)
    assert aviso.category == "cobros" and aviso.target == {"entity": "referido", "id": str(fila.id), "section": None}
    assert "Panadería" not in f"{aviso.title} {aviso.body} {aviso.data}" and str(referido) not in str(aviso.data)
    [rastro] = await _auditoria(referidor, "referido_calificado")
    assert rastro.input["referral_id"] == str(fila.id) and rastro.output["estado"] == "en_espera"


async def test_ref07_el_alta_llega_antes_que_el_pago_y_el_pago_califica(vendedor) -> None:
    referidor, referido = await _negocio(), await _negocio()
    await _alta_manual(referido, await _codigo(referidor))
    assert (await _fila(referidor, referido)).estado == "atribuido"

    await _pagar(referido, plan="premium")
    await _pago_aplicado(referido)
    fila = await _fila(referidor, referido)
    assert (fila.estado, fila.plan_id, fila.recompensa_referidor, fila.recompensa_referido) == ("en_espera", "premium", 7_000, 3_000)


async def test_ref07_repetir_los_eventos_no_duplica_la_fila_ni_el_aviso_ni_la_auditoria(vendedor) -> None:
    from core.referrals.consumidores import evaluar_calificacion

    referidor, referido = await _negocio(), await _negocio()
    codigo = await _codigo(referidor)
    await _pagar(referido)
    for _ in range(2):
        await _alta_manual(referido, codigo)
        await _pago_aplicado(referido)
    fila = await _fila(referidor, referido)
    assert await evaluar_calificacion(fila.id, referidor) == "ya_resuelto"

    from core.db.models import Referral

    assert await _contar(referidor, Referral, Referral.referido_tenant_id == referido) == 1
    assert len(await _notificaciones(referidor)) == 1 and len(await _auditoria(referidor, "referido_calificado")) == 1
    assert (await _fila(referidor, referido)).libera_en == fila.libera_en  # lo congelado no se rehace


async def test_ref07_dos_evaluaciones_a_la_vez_califican_una_sola_vez(vendedor) -> None:
    from core.referrals.consumidores import evaluar_calificacion

    referidor, referido = await _negocio(), await _negocio()
    await _alta_manual(referido, await _codigo(referidor))
    fila = await _fila(referidor, referido)
    await _pagar(referido)
    resultados = await asyncio.gather(*(evaluar_calificacion(fila.id, referidor) for _ in range(4)))
    assert sorted(resultados).count("en_espera") == 1 and set(resultados) <= {"en_espera", "ya_resuelto"}
    assert len(await _notificaciones(referidor)) == 1 and len(await _auditoria(referidor, "referido_calificado")) == 1


async def test_ref07_un_codigo_invalido_o_desconocido_no_da_a_luz_nada_y_no_lanza(vendedor) -> None:
    referidor, referido = await _negocio(), await _negocio()
    for codigo in (None, "", "corto", "OOOO1111", "ZZZZ2345"):
        await _alta_manual(referido, codigo)
    assert await _fila(referidor, referido) is None
    from core.db.models import Referral

    assert await _contar(referidor, Referral) == 0


async def test_ref07_no_se_refiere_a_si_mismo_ni_con_un_referidor_inactivo_ni_a_un_negocio_ya_referido(vendedor) -> None:
    from core.db.models import Referral, Tenant
    from core.db.session import get_session

    yo, otro = await _negocio(), await _negocio()
    await _alta_manual(yo, await _codigo(yo))  # su propio código
    assert await _fila(yo, yo) is None

    suspendido = await _negocio()
    codigo = await _codigo(suspendido)
    async with get_session() as session:
        (await session.get(Tenant, suspendido)).status = "suspended"
    await _alta_manual(otro, codigo)
    assert await _fila(suspendido, otro) is None

    primero, segundo, nuevo = await _negocio(), await _negocio(), await _negocio()
    await _alta_manual(nuevo, await _codigo(primero))
    await _alta_manual(nuevo, await _codigo(segundo))  # un negocio se refiere una vez en su vida
    assert await _fila(primero, nuevo) is not None and await _fila(segundo, nuevo) is None
    assert await _contar(segundo, Referral) == 0


# ------------------------------------------------------------------ reglas de calificación
async def test_ref07_free_pago_manual_y_programa_apagado_no_califican(vendedor) -> None:
    from core.referrals import programa
    from core.referrals.consumidores import evaluar_calificacion

    referidor, referido = await _negocio(), await _negocio()
    await _alta_manual(referido, await _codigo(referidor))
    fila = await _fila(referidor, referido)
    await _pago_aplicado(referido)  # Free: no hay pago
    assert (await _fila(referidor, referido)).estado == "atribuido"

    assert (await _pagar(referido, provider="plataforma")).resultado == "aplicado"  # la renovación / pago del master
    await _pago_aplicado(referido)
    assert (await _fila(referidor, referido)).estado == "atribuido"

    await programa.fijar_activo(vendedor, encender=False, motivo="prueba", por="test")
    await _pagar(referido, provider="asistente", mas_dias=40)  # otro período: dos pagos del mismo no caben
    await _pago_aplicado(referido)
    assert await evaluar_calificacion(fila.id, referidor) == "programa_apagado"
    assert (await _fila(referidor, referido)).estado == "atribuido" and not await _notificaciones(referidor)

    await programa.fijar_activo(vendedor, encender=True, motivo="prueba", por="test")  # lo recoge la siguiente evaluación
    assert await evaluar_calificacion(fila.id, referidor) == "en_espera"


async def test_ref07_un_plan_sin_recompensa_queda_rechazado_con_su_motivo(vendedor, monkeypatch) -> None:
    from core.referrals import consumidores

    referidor, referido = await _negocio(), await _negocio()
    await _alta_manual(referido, await _codigo(referidor))
    await _pagar(referido)
    monkeypatch.setattr(consumidores, "recompensa_del_plan", lambda *_: None)
    await _pago_aplicado(referido)
    fila = await _fila(referidor, referido)
    assert (fila.estado, fila.motivo_codigo, fila.motivo_publico) == ("rechazado", "plan_sin_recompensa", consumidores.MOTIVO_PUBLICO)
    assert fila.pago_id is None and not await _notificaciones(referidor)
    [rastro] = await _auditoria(referidor, "referido_rechazado")
    assert rastro.output["motivo_codigo"] == "plan_sin_recompensa" and rastro.input["pago_id"]


async def test_ref07_el_mismo_dueno_queda_rechazado_con_un_motivo_publico_generico(vendedor) -> None:
    from core.referrals.consumidores import MOTIVO_PUBLICO

    referidor, referido = await _negocio(), await _negocio()
    cuenta = await _cuenta()
    await _owner(referidor, cuenta)
    await _pagar(referido)
    await _alta_manual(referido, await _codigo(referidor), admin_id=cuenta)  # la cuenta del alta es el owner del referidor
    fila = await _fila(referidor, referido)
    assert (fila.estado, fila.motivo_codigo, fila.motivo_publico) == ("rechazado", "mismo_dueno", MOTIVO_PUBLICO)
    assert not await _notificaciones(referidor)
    # un reintento no lo revive
    await _pago_aplicado(referido)
    assert (await _fila(referidor, referido)).estado == "rechazado"


async def _alta_automatica(
    vendedor: uuid.UUID, referidor: uuid.UUID, referido: uuid.UUID, *, detalle: dict[str, Any] | None = None,
    huellas: list[str] | None = None, vence_en: datetime | None = None, referencia: str | None = None,
    formulario: bool = False,
) -> tuple[uuid.UUID, dict[str, Any]]:
    """Un alta automática del vendedor: pedido, registro completado y atribución vigente del cliente."""
    from core.db.models import PedidoDeAlta, ProvisioningRequest, ReferralAttribution, Tenant
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    referencia = referencia or f"R07-{uuid.uuid4().hex[:8]}"
    cliente, registro, codigo = uuid.uuid4(), uuid.uuid4(), await _codigo(referidor)
    async with get_session() as session:
        slug = (await session.get(Tenant, vendedor)).slug
    async with tenant_scope(vendedor):
        async with get_session() as session:
            session.add(
                ProvisioningRequest(
                    id=registro, tenant_id=vendedor, referencia=referencia, customer_id=cliente, estado="completado",
                    negocio_tenant_id=referido, negocio_slug=f"n-{referido.hex[:8]}", detalle=detalle or {},
                )
            )
            session.add(PedidoDeAlta(tenant_id=vendedor, referencia=referencia, customer_id=cliente, huellas=huellas or []))
            session.add(
                ReferralAttribution(
                    tenant_id=vendedor, customer_id=cliente, codigo=codigo,
                    conversation_id=None if formulario else uuid.uuid4(),
                    origen="formulario" if formulario else "chat", referidor_tenant_id=referidor, vence_en=vence_en or datetime.now(UTC) + timedelta(days=30),
                )
            )
    return registro, {
        "origen": "automatica", "plan_id": "basic", "vendedor_slug": slug, "customer_id": str(cliente),
        "provisioning_request_id": str(registro),
    }


async def _alta_con_payload(referido: uuid.UUID, payload: dict[str, Any]) -> None:
    from core.referrals.consumidores import on_negocio_completado

    await _en(referido, lambda: on_negocio_completado(**payload, tenant_id=str(referido)))


async def _estado_atribucion(vendedor: uuid.UUID, payload: dict[str, Any]) -> str:
    from core.db.models import ReferralAttribution
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(vendedor):
        async with get_session() as session:
            return (
                await session.execute(
                    select(ReferralAttribution.estado).where(ReferralAttribution.customer_id == uuid.UUID(payload["customer_id"]))
                )
            ).scalar_one()


async def test_ref07_el_alta_automatica_usa_la_atribucion_la_consume_y_califica(vendedor) -> None:
    referidor, referido = await _negocio(), await _negocio()
    await _pagar(referido, plan="empresarial")
    _, payload = await _alta_automatica(vendedor, referidor, referido)
    await _alta_con_payload(referido, payload)
    fila = await _fila(referidor, referido)
    assert (fila.estado, fila.via, fila.plan_id, fila.recompensa_referidor) == ("en_espera", "asistente", "empresarial", 18_000)
    assert await _estado_atribucion(vendedor, payload) == "consumida"
    await _alta_con_payload(referido, payload)  # el mismo evento otra vez
    assert len(await _notificaciones(referidor)) == 1


async def test_ref07_un_alta_aprobada_en_revision_nace_con_via_revision(vendedor) -> None:
    referidor, referido = await _negocio(), await _negocio()
    _, payload = await _alta_automatica(vendedor, referidor, referido, detalle={"aprobacion": {"por": "master"}})
    await _alta_con_payload(referido, payload)
    assert (await _fila(referidor, referido)).via == "revision"


async def test_ref18_un_codigo_del_formulario_de_la_landing_nace_con_via_landing(vendedor) -> None:
    referidor, referido = await _negocio(), await _negocio()
    _, payload = await _alta_automatica(vendedor, referidor, referido, formulario=True)
    await _alta_con_payload(referido, payload)
    fila = await _fila(referidor, referido)
    assert fila is not None and fila.via == "landing"
    assert await _estado_atribucion(vendedor, payload) == "consumida"


async def test_ref18_un_alta_aprobada_en_revision_con_codigo_del_formulario_sigue_siendo_landing(vendedor) -> None:
    referidor, referido = await _negocio(), await _negocio()
    _, payload = await _alta_automatica(
        vendedor, referidor, referido, detalle={"aprobacion": {"por": "master"}}, formulario=True
    )
    await _alta_con_payload(referido, payload)
    assert (await _fila(referidor, referido)).via == "landing"


async def test_ref07_una_atribucion_vencida_o_ajena_no_da_a_luz_nada(vendedor) -> None:
    referidor, referido = await _negocio(), await _negocio()
    _, vencida = await _alta_automatica(vendedor, referidor, referido, vence_en=datetime.now(UTC) - timedelta(days=1))
    await _alta_con_payload(referido, vencida)
    assert await _fila(referidor, referido) is None and await _estado_atribucion(vendedor, vencida) == "vigente"
    await _alta_con_payload(referido, {**vencida, "vendedor_slug": "no-es-vendedor"})
    assert await _fila(referidor, referido) is None


async def test_ref07_el_correo_o_las_huellas_del_referidor_en_el_alta_rechazan(vendedor) -> None:
    from core.provisioning.antiabuso import huella
    from core.provisioning.consumer import huella_del_correo

    # Mismo correo: el alta del referido usa la huella del correo de un owner del referidor.
    referidor, referido = await _negocio(), await _negocio()
    correo = f"mismo.{uuid.uuid4().hex[:8]}@example.com"
    await _owner(referidor, await _cuenta(correo))
    _, payload = await _alta_automatica(vendedor, referidor, referido, detalle={"correo": huella_del_correo(correo)})
    await _pagar(referido)
    await _alta_con_payload(referido, payload)
    assert (await _fila(referidor, referido)).motivo_codigo == "mismo_correo"

    # Misma persona: el pedido del referido comparte la huella del teléfono con el pedido del alta del referidor.
    referidor2, referido2 = await _negocio(), await _negocio()
    huella_tel = huella("tel", "3001234567")
    # el alta del propio referidor: un pedido completado cuyo negocio es `referidor2`
    await _alta_automatica(vendedor, referidor2, referidor2, huellas=[huella_tel, huella("doc", "900123")])
    _, payload2 = await _alta_automatica(vendedor, referidor2, referido2, huellas=[huella("doc", "900123")])
    await _pagar(referido2)
    await _alta_con_payload(referido2, payload2)
    fila2 = await _fila(referidor2, referido2)
    assert (fila2.estado, fila2.motivo_codigo) == ("rechazado", "misma_persona")


async def test_ref18_el_antiabuso_rechaza_un_referido_de_la_landing_con_el_mismo_correo_o_telefono(vendedor) -> None:
    """Nada cambia por entrar por el formulario: la calificación corre sobre las huellas del pedido de alta."""
    from core.provisioning.antiabuso import huella
    from core.provisioning.consumer import huella_del_correo

    referidor, referido = await _negocio(), await _negocio()
    correo = f"mismo.{uuid.uuid4().hex[:8]}@example.com"
    await _owner(referidor, await _cuenta(correo))
    _, payload = await _alta_automatica(
        vendedor, referidor, referido, detalle={"correo": huella_del_correo(correo)}, formulario=True
    )
    await _pagar(referido)
    await _alta_con_payload(referido, payload)
    fila = await _fila(referidor, referido)
    assert (fila.via, fila.estado, fila.motivo_codigo) == ("landing", "rechazado", "mismo_correo")

    referidor2, referido2 = await _negocio(), await _negocio()
    huella_tel = huella("tel", "3001234567")
    await _alta_automatica(vendedor, referidor2, referidor2, huellas=[huella_tel, huella("doc", "900123")])
    _, payload2 = await _alta_automatica(vendedor, referidor2, referido2, huellas=[huella("doc", "900123")], formulario=True)
    await _pagar(referido2)
    await _alta_con_payload(referido2, payload2)
    fila2 = await _fila(referidor2, referido2)
    assert (fila2.via, fila2.estado, fila2.motivo_codigo) == ("landing", "rechazado", "misma_persona")


# ------------------------------------------------------------------ aislamiento
async def test_ref07_el_referido_no_ve_la_fila_ni_se_toca_una_atribucion_bajo_otro_scope(vendedor) -> None:
    from core.db.models import Referral, ReferralAttribution
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    referidor, referido = await _negocio(), await _negocio()
    _, payload = await _alta_automatica(vendedor, referidor, referido)
    await _alta_con_payload(referido, payload)
    assert await _fila(referidor, referido) is not None

    assert await _contar(referido, Referral) == 0  # bajo el scope del referido, la fila del referidor no existe
    assert await _contar(vendedor, Referral) == 0
    async with tenant_scope(referido):  # tampoco puede consumir ni ver la atribución del vendedor
        async with get_session() as session:
            assert (await session.execute(select(func.count()).select_from(ReferralAttribution))).scalar_one() == 0
            hecho = await session.execute(update(ReferralAttribution).values(estado="descartada"))
            assert hecho.rowcount == 0
    assert await _estado_atribucion(vendedor, payload) == "consumida"


async def test_ref07_los_eventos_reales_del_outbox_llegan_a_los_consumidores(vendedor) -> None:
    from core.composicion.core_handlers import ensure_core_handlers
    from core.db.session import get_session
    from core.events.outbox import emit_domain
    from core.shared.events import ON_NEGOCIO_COMPLETADO
    from core.tasks.domain_events_dispatch import dispatch_due_events

    referidor, referido = await _negocio(), await _negocio()
    codigo = await _codigo(referidor)
    await _pagar(referido, plan="basic")  # emite `billing.plan_payment_applied`
    from core.shared.tenant import tenant_scope

    async with tenant_scope(referido):
        async with get_session() as session:
            await emit_domain(
                session, tenant_id=referido, topic=ON_NEGOCIO_COMPLETADO, dedupe_key=f"negocio_completado:{referido}",
                payload={"origen": "manual", "plan_id": "free", "codigo_referido": codigo, "admin_id": None},
            )
    ensure_core_handlers()
    await dispatch_due_events(limit=1000)
    await dispatch_due_events(limit=1000)
    fila = await _fila(referidor, referido)
    assert fila is not None and fila.estado == "en_espera" and len(await _notificaciones(referidor)) == 1


async def test_ref07_un_registro_de_otro_negocio_o_sin_scope_no_se_acepta(vendedor) -> None:
    from core.referrals.consumidores import on_negocio_completado, on_plan_payment_applied

    referidor, referido, otro = await _negocio(), await _negocio(), await _negocio()
    _, payload = await _alta_automatica(vendedor, referidor, otro)  # el registro es del negocio `otro`
    await _alta_con_payload(referido, payload)
    assert await _fila(referidor, referido) is None and await _estado_atribucion(vendedor, payload) == "vigente"
    # un cliente ajeno en el payload no cambia a quién se atribuye: manda el del registro
    await _alta_con_payload(otro, {**payload, "customer_id": str(uuid.uuid4())})
    assert (await _fila(referidor, otro)).estado == "atribuido"
    with pytest.raises(RuntimeError):
        await on_negocio_completado(origen="manual")
    with pytest.raises(RuntimeError):
        await on_plan_payment_applied()


async def test_ref07_el_antiabuso_ve_el_pedido_aunque_el_negocio_aun_no_este_fijado_en_el_registro(vendedor) -> None:
    from core.db.models import ProvisioningRequest
    from core.db.session import get_session
    from core.provisioning.consumer import huella_del_correo
    from core.shared.tenant import tenant_scope

    referidor, referido = await _negocio(), await _negocio()
    correo = f"hueco.{uuid.uuid4().hex[:8]}@example.com"
    await _owner(referidor, await _cuenta(correo))
    await _pagar(referido)  # el pago llegó antes que el alta
    registro, payload = await _alta_automatica(vendedor, referidor, referido, detalle={"correo": huella_del_correo(correo)})
    async with tenant_scope(vendedor):  # el evento corre antes de `negocio_tenant_id` (otra transacción de `_completar`)
        async with get_session() as session:
            await session.execute(update(ProvisioningRequest).where(ProvisioningRequest.id == registro).values(negocio_tenant_id=None))
    await _alta_con_payload(referido, payload)
    assert (await _fila(referidor, referido)).motivo_codigo == "mismo_correo"


async def test_ref07_si_la_evaluacion_fallo_el_reintento_del_alta_la_repite(vendedor, monkeypatch) -> None:
    from core.referrals import consumidores

    referidor, referido = await _negocio(), await _negocio()
    await _pagar(referido)
    _, payload = await _alta_automatica(vendedor, referidor, referido)
    original = consumidores.evaluar_calificacion

    async def falla(*_a, **_k):
        raise RuntimeError("falla transitoria")

    monkeypatch.setattr(consumidores, "evaluar_calificacion", falla)
    with pytest.raises(RuntimeError):
        await _alta_con_payload(referido, payload)
    assert (await _fila(referidor, referido)).estado == "atribuido"  # nació; la atribución ya está consumida
    monkeypatch.setattr(consumidores, "evaluar_calificacion", original)
    await _alta_con_payload(referido, payload)  # el reintento del outbox
    assert (await _fila(referidor, referido)).estado == "en_espera"
