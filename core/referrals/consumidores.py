"""Nacimiento y calificación de un referido (HU-REF-07, SPEC-55, ADR-0214 §5 y §8).

Dos consumidores del outbox (ADR-0107) que corren bajo el `tenant_scope` del NEGOCIO REFERIDO (el del evento):

- `on_negocio_completado`: el alta terminó. Resuelve el referidor (la atribución vigente del cliente, o el código del
  alta manual), inserta la fila `referrals` en el tenant del referidor (`atribuido`), consume la atribución en el
  vendedor y llama a `evaluar_calificacion`.
- `on_plan_payment_applied`: un pago de plan se aplicó. Si el negocio no es referido, sale (una consulta por índice).

`evaluar_calificacion` es idempotente y la llaman el nacimiento, el pago y (HU-REF-08) el cron `recalificar`:
**reunir primero, bloquear al final**. Lee bajo el scope del referido (el pago), del vendedor (la cuenta y las huellas
del alta) y de las tablas de sistema; después abre UNA transacción corta bajo el scope del referidor con `FOR UPDATE`
de la fila, hace la transición condicional y escribe la notificación y la auditoría en la misma sesión (no hay
transición sin rastro). Nunca abre la sesión de otro tenant sosteniendo ese candado.

Errores: lo que no tiene arreglo reintentando (código inválido, sin atribución, referidor inactivo, sin pago que
califique, programa apagado) se registra y se sale: lanzar mandaría el evento a reintentos y a la bandeja de fallos por
algo que nunca va a salir. Solo los errores transitorios de base de datos suben (el outbox reintenta).

Sin PII en logs: ids, estado y el código de la regla; nunca nombres, correos, teléfonos ni documentos.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, false, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError

from core.db.models import (
    Admin,
    AuditLog,
    DomainEvent,
    Referral,
    ReferralAttribution,
    SubscriptionPayment,
    Tenant,
    TenantUser,
)
from core.db.session import get_session
from core.notifications.catalog import referido_calificado
from core.notifications.service import notify
from core.observability import metricas_negocio as metricas
from core.provisioning.antiabuso import huella_del_correo, pedido_de_alta
from core.provisioning.vendedores import primer_vendedor, vendedores_configurados
from core.referrals import programa
from core.referrals.anulacion import ANULA_PAGO_REVERTIDO, anular_en_sesion
from core.shared.events import ON_NEGOCIO_COMPLETADO
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id, tenant_scope

log = get_logger(__name__)

ACTOR = "referidos"

# Alfabeto de `referral_codes.codigo` (migración 0164): sin 0 O 1 I L.
_CODIGO = re.compile(r"^[ABCDEFGHJKMNPQRSTUVWXYZ2-9]{8}$")
_SEPARADORES = re.compile(r"[\s\-_]+")

# Un único motivo público para todo rechazo: nunca dice qué señal saltó (ADR-0214 §8).
MOTIVO_PUBLICO = "No cumple las condiciones del programa de referidos."

# Códigos internos del motivo (`motivo_codigo`). Solo los ve el master.
REGLA_MISMO_DUENO = "mismo_dueno"
REGLA_MISMO_CORREO = "mismo_correo"
REGLA_MISMA_PERSONA = "misma_persona"
MOTIVO_PLAN_SIN_RECOMPENSA = "plan_sin_recompensa"


# ------------------------------------------------------------------ puros
def normalizar_codigo(valor: Any) -> str | None:
    """Mayúsculas y sin espacios ni guiones; None si no tiene la forma de un código (8 del alfabeto)."""
    limpio = _SEPARADORES.sub("", str(valor or "")).upper()
    return limpio if _CODIGO.match(limpio) else None


@dataclass(frozen=True)
class SenalesDelAlta:
    """Lo que se sabe de un lado del alta, sin el dato en claro: cuentas, huellas del correo y huellas `tel:`/`doc:`."""

    admin_ids: frozenset[uuid.UUID] = frozenset()
    correos: frozenset[str] = frozenset()
    huellas: frozenset[str] = frozenset()


def decidir_antiabuso(referido: SenalesDelAlta, referidor: SenalesDelAlta) -> str | None:
    """La primera regla que salta (en el orden del ADR-0214 §8) o None. Pura: no lee nada."""
    if referido.admin_ids & referidor.admin_ids:
        return REGLA_MISMO_DUENO
    if referido.correos & referidor.correos:
        return REGLA_MISMO_CORREO
    if referido.huellas & referidor.huellas:
        return REGLA_MISMA_PERSONA
    return None


def recompensa_del_plan(config: dict[str, Any], plan_id: str) -> tuple[int, int] | None:
    """(referidor, referido) del plan, o None si el plan no genera recompensa (Free, o un plan sin entrada)."""
    montos = (config.get("recompensas") or {}).get(plan_id)
    if not isinstance(montos, dict):
        return None
    referidor, referido = montos.get("referidor"), montos.get("referido")
    if not all(isinstance(m, int) and not isinstance(m, bool) and m > 0 for m in (referidor, referido)):
        return None
    return referidor, referido


# ------------------------------------------------------------------ lecturas de apoyo
async def _tenant_activo(tenant_id: uuid.UUID) -> Tenant | None:
    """`tenants` es tabla de sistema: se lee sin depender de la RLS."""
    async with get_session() as session:
        tenant = await session.get(Tenant, tenant_id)
    if tenant is None or tenant.deleted_at is not None or tenant.status != "active":
        return None
    return tenant


async def _vendedor_del_programa() -> uuid.UUID | None:
    """El programa es uno solo y vive en el primer vendedor de la allowlist (HU-REF-04, ADR-0214 §7)."""
    elegido = primer_vendedor()
    return elegido if elegido is not None and elegido in vendedores_configurados() else None


vendedor_del_programa = _vendedor_del_programa  # público: lo usan las sondas de observabilidad


async def _vendedor_por_slug(slug: Any) -> uuid.UUID | None:
    texto = str(slug or "").strip()
    if not texto:
        return None
    async with get_session() as session:
        tid = (await session.execute(select(Tenant.id).where(Tenant.slug == texto))).scalar_one_or_none()
    return tid if tid is not None and tid in vendedores_configurados() else None


def _uuid(valor: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(valor))
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ nacimiento
@dataclass
class _Origen:
    referidor: uuid.UUID
    codigo: str
    via: str
    alta_referencia: str
    atribucion_id: uuid.UUID | None = None
    vendedor: uuid.UUID | None = None


async def _origen_automatico(referido: uuid.UUID, payload: dict[str, Any]) -> _Origen | None:
    from core.db.models import ProvisioningRequest

    vendedor = await _vendedor_por_slug(payload.get("vendedor_slug"))
    registro_id = _uuid(payload.get("provisioning_request_id"))
    if vendedor is None or registro_id is None:
        log.warning("referral_alta_sin_vendedor", referido_id=str(referido))
        return None
    async with tenant_scope(vendedor):
        async with get_session() as session:
            registro = (
                await session.execute(
                    select(ProvisioningRequest).where(
                        ProvisioningRequest.tenant_id == vendedor, ProvisioningRequest.id == registro_id
                    )
                )
            ).scalar_one_or_none()
            # El registro manda: tiene que ser el del negocio del evento (`negocio_tenant_id` se fija después de
            # emitir, así que vacío vale; otro negocio no) y el cliente sale de él, no del payload.
            if registro is None or registro.negocio_tenant_id not in (None, referido):
                log.warning("referral_alta_no_coincide", referido_id=str(referido))
                return None
            customer_id = registro.customer_id
            if customer_id is None:
                return None
            atribucion = (
                await session.execute(
                    select(ReferralAttribution)
                    .where(
                        ReferralAttribution.tenant_id == vendedor,
                        ReferralAttribution.customer_id == customer_id,
                        ReferralAttribution.estado == "vigente",
                        ReferralAttribution.vence_en > datetime.now(UTC),
                    )
                    .order_by(ReferralAttribution.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if atribucion is None:
                return None
            if atribucion.origen == "formulario":
                # El código vino en el alta de la landing (HU-REF-18); manda sobre `aprobacion`: un alta de la landing
                # que pasó por revisión sigue siendo de la landing.
                via = "landing"
            else:
                via = "revision" if (registro.detalle or {}).get("aprobacion") else "asistente"
            # Se usa el referidor GUARDADO: si el owner regeneró su código, el viejo ya está `retirado`.
            return _Origen(
                referidor=atribucion.referidor_tenant_id,
                codigo=atribucion.codigo,
                via=via,
                alta_referencia=registro.referencia,
                atribucion_id=atribucion.id,
                vendedor=vendedor,
            )


async def _origen_manual(referido: uuid.UUID, payload: dict[str, Any]) -> _Origen | None:
    codigo = normalizar_codigo(payload.get("codigo_referido"))
    if codigo is None:
        return None  # sin código, o con uno que no tiene la forma: no frena el alta ni hay nada que registrar
    async with get_session() as session:
        referidor = (await session.execute(text("select referral_resolve_code(:c)"), {"c": codigo})).scalar_one_or_none()
    if referidor is None:
        log.info("referral_codigo_desconocido", referido_id=str(referido))
        return None
    return _Origen(referidor=referidor, codigo=codigo, via="manual", alta_referencia=f"manual:{referido}")


def _saneado(exc: DBAPIError) -> RuntimeError:
    """El despachador guarda `str(exc)` en `domain_events.last_error` del negocio referido, que su dueño puede ver: un
    CHECK de `referrals` traería la fila del referidor. Se relanza solo con el tipo, y el outbox reintenta igual."""
    return RuntimeError(f"referidos: error de base de datos ({type(exc.orig).__name__})")


async def on_negocio_completado(**payload: Any) -> None:
    """`provisioning.negocio_completado`: da a luz la fila del referido si el alta traía un código válido."""
    try:
        await _on_negocio_completado(payload)
    except DBAPIError as exc:
        raise _saneado(exc) from None


async def _on_negocio_completado(payload: dict[str, Any]) -> None:
    referido = get_current_tenant_id()
    if referido is None:
        raise RuntimeError("referidos: el evento llegó sin tenant_scope")
    if payload.get("origen") == "manual":
        origen = await _origen_manual(referido, payload)
    else:
        origen = await _origen_automatico(referido, payload)
    if origen is None:
        await _reintentar_evaluacion(referido)
        return
    if origen.referidor == referido or await _tenant_activo(origen.referidor) is None:
        log.warning("referral_referidor_no_valido", referido_id=str(referido), referidor_id=str(origen.referidor))
        return
    negocio = await _tenant_activo(referido)
    nombre = ((negocio.name or negocio.slug) if negocio else "")[:200] or "Negocio"

    referral_id = await _nacer(origen, referido, nombre)
    if referral_id is None:
        # Otro referidor ya tiene a este negocio (índice global): un negocio se refiere una vez en su vida.
        log.info("referral_negocio_ya_referido", referido_id=str(referido))
        return
    if origen.atribucion_id is not None and origen.vendedor is not None:
        await _consumir_atribucion(origen.vendedor, origen.atribucion_id)
    await evaluar_calificacion(referral_id, origen.referidor)


async def _reintentar_evaluacion(referido: uuid.UUID) -> None:
    """Un reintento del evento llega con la atribución ya `consumida`: si la fila ya nació y quedó sin evaluar (falló
    la evaluación tras el nacimiento), se evalúa ahora. Un negocio que no es referido sale en una consulta."""
    async with get_session() as session:
        fila = (await session.execute(text("select id, tenant_id from referral_del_negocio(:t)"), {"t": referido})).first()
    if fila is not None:
        await evaluar_calificacion(fila.id, fila.tenant_id)


async def _nacer(origen: _Origen, referido: uuid.UUID, nombre: str) -> uuid.UUID | None:
    """INSERT … ON CONFLICT (referido_tenant_id) DO NOTHING bajo el scope del referidor. Con el programa apagado la
    fila nace igual (no mueve dinero y el evento no se vuelve a entregar): la calificación es la que se frena."""
    async with tenant_scope(origen.referidor):
        async with get_session() as session:
            nuevo = (
                await session.execute(
                    pg_insert(Referral)
                    .values(
                        tenant_id=origen.referidor,
                        referido_tenant_id=referido,
                        referido_nombre=nombre,
                        alta_referencia=origen.alta_referencia[:200],
                        via=origen.via,
                        codigo=origen.codigo,
                    )
                    .on_conflict_do_nothing(index_elements=["referido_tenant_id"])
                    .returning(Referral.id)
                )
            ).scalar_one_or_none()
            existente = nuevo
            if nuevo is None:
                existente = (
                    await session.execute(
                        select(Referral.id).where(Referral.tenant_id == origen.referidor, Referral.referido_tenant_id == referido)
                    )
                ).scalar_one_or_none()
    if nuevo is not None:  # tras el commit: un reintento del evento tras un commit fallido no cuenta dos veces
        log.info("referral_nacido", referral_id=str(nuevo), via=origen.via)
        metricas.referido_transicion("atribuido")
    return existente


async def _consumir_atribucion(vendedor: uuid.UUID, atribucion_id: uuid.UUID) -> None:
    async with tenant_scope(vendedor):
        async with get_session() as session:
            await session.execute(
                update(ReferralAttribution)
                .where(
                    ReferralAttribution.tenant_id == vendedor,
                    ReferralAttribution.id == atribucion_id,
                    ReferralAttribution.estado == "vigente",
                )
                .values(estado="consumida")
            )


# ------------------------------------------------------------------ pago
async def on_plan_payment_applied(**payload: Any) -> None:
    """`billing.plan_payment_applied`: si el negocio es referido, evalúa su calificación; si no, no hace nada."""
    try:
        await _on_plan_payment_applied()
    except DBAPIError as exc:
        raise _saneado(exc) from None


async def _on_plan_payment_applied() -> None:
    referido = get_current_tenant_id()
    if referido is None:
        raise RuntimeError("referidos: el evento llegó sin tenant_scope")
    async with get_session() as session:
        fila = (await session.execute(text("select id, tenant_id from referral_del_negocio(:t)"), {"t": referido})).first()
    if fila is None:
        return
    await evaluar_calificacion(fila.id, fila.tenant_id)


# ------------------------------------------------------------------ reversa del pago
# Marca de revisión de un referido `otorgado` cuyo pago se revirtió: el abono no se deshace (no hay abonos negativos),
# así que la fila queda marcada para resolverlo a mano. Va en `ultimo_motivo_espera`, que el trigger de 0164 deja libre
# en cualquier estado; así no hace falta otra columna ni tocar `referrals_inmutable`.
MARCA_REVERSA_TRAS_OTORGAR = "pago_revertido_tras_otorgar"


async def on_plan_payment_reversed(**payload: Any) -> None:
    """`billing.plan_payment_reversed` (HU-REF-09): el proveedor revirtió un pago de plan ya aprobado. Si el negocio no
    es referido, no hace nada. Corre aunque el programa esté apagado: anular o marcar no mueve dinero y el evento no se
    vuelve a entregar (la liberación lee `revertido_en` del pago como respaldo)."""
    try:
        await _on_plan_payment_reversed(payload)
    except DBAPIError as exc:
        raise _saneado(exc) from None


async def _on_plan_payment_reversed(payload: dict[str, Any]) -> str:
    referido = get_current_tenant_id()
    if referido is None:
        raise RuntimeError("referidos: el evento llegó sin tenant_scope")
    pago_id = _uuid(payload.get("payment_id"))
    if pago_id is None:
        log.error("referral_reversa_sin_pago", referido_id=str(referido))
        return "sin_pago"
    async with get_session() as session:
        fila = (await session.execute(text("select id, tenant_id from referral_del_negocio(:t)"), {"t": referido})).first()
    if fila is None:
        # Un negocio que no es referido, o una reversa anterior al nacimiento: esa la cubre `revertido_en` del pago.
        return "no_es_referido"
    return await aplicar_reversa(fila.id, fila.tenant_id, referido, pago_id)


async def _quedan_pagos_que_cuentan(referido: uuid.UUID) -> bool:
    """¿Le queda al referido algún pago de plan aprobado y no revertido? Mismo criterio que `referral_trabajo_pendiente`
    (0165). Bajo el scope del referido y ANTES de bloquear la fila del referidor: nunca dos scopes a la vez."""
    async with tenant_scope(referido):
        async with get_session() as session:
            return (
                await session.execute(
                    select(SubscriptionPayment.id)
                    .where(
                        SubscriptionPayment.tenant_id == referido,
                        SubscriptionPayment.concepto == "plan",
                        SubscriptionPayment.status == "aprobado",
                        SubscriptionPayment.revertido_en.is_(None),
                        SubscriptionPayment.amount_cop > 0,
                        SubscriptionPayment.deleted_at.is_(None),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none() is not None


async def aplicar_reversa(referral_id: uuid.UUID, referidor: uuid.UUID, referido: uuid.UUID, pago_id: uuid.UUID) -> str:
    """Efecto de la reversa de `pago_id` sobre la fila del referido, idempotente por estado. Devuelve el resultado
    (para logs y tests): `anulado | marcado | sigue_atribuido | otro_pago | ya_marcado | ya_resuelto | no_encontrado`.

    - `atribuido`: no tiene pago congelado (`pago_id` es null), así que no se puede comparar: ADR-0214 §4 pone «pago
      revertido» en esa arista y se anula, salvo que al referido le quede otro pago que cuente (entonces la fila
      sigue y ese pago la calificará o la vencerá el cron).
    - `en_espera`: solo si el pago revertido es el congelado. Otro pago del negocio no la toca.
    - `otorgado`: el abono del referidor no se deshace. Marca de revisión + alerta crítica, una sola vez, y el regalo del
      referido que aún no salió pasa a `omitido`.
    """
    restan = await _quedan_pagos_que_cuentan(referido)  # reunir primero, bloquear al final
    ahora = datetime.now(UTC)
    alertar = False
    async with tenant_scope(referidor):
        async with get_session() as session:
            fila = (
                await session.execute(
                    select(Referral).where(Referral.tenant_id == referidor, Referral.id == referral_id).with_for_update()
                )
            ).scalar_one_or_none()
            if fila is None:
                return "no_encontrado"
            if fila.estado == "atribuido":
                if restan:
                    return "sigue_atribuido"
                await anular_en_sesion(
                    session, fila, ANULA_PAGO_REVERTIDO, ahora, desde="atribuido", actor=ACTOR, detalle={"pago_id": str(pago_id)}
                )
                resultado = "anulado"
            elif fila.estado in ("en_espera", "otorgado") and fila.pago_id != pago_id:
                log.info("referral_reversa_de_otro_pago", referral_id=str(referral_id), estado=fila.estado)
                return "otro_pago"
            elif fila.estado == "en_espera":
                await anular_en_sesion(
                    session,
                    fila,
                    ANULA_PAGO_REVERTIDO,
                    ahora,
                    desde="en_espera",
                    actor=ACTOR,
                    detalle={"pago_id": str(pago_id)},
                )
                resultado = "anulado"
            elif fila.estado == "otorgado":
                regalo_antes = fila.regalo_referido_estado
                hecho = await session.execute(
                    update(Referral)
                    .where(
                        Referral.tenant_id == referidor,
                        Referral.id == referral_id,
                        Referral.estado == "otorgado",
                        Referral.ultimo_motivo_espera.is_distinct_from(MARCA_REVERSA_TRAS_OTORGAR),
                    )
                    .values(
                        ultimo_motivo_espera=MARCA_REVERSA_TRAS_OTORGAR,
                        # El regalo del referido que todavía no se entregó no sale: el pago que lo originó no llegó
                        # (el trigger de 0164 deja pasar `pendiente → omitido`). Uno ya entregado no se toca.
                        regalo_referido_estado=case(
                            (Referral.regalo_referido_estado == "pendiente", "omitido"),
                            else_=Referral.regalo_referido_estado,
                        ),
                    )
                )
                if hecho.rowcount != 1:
                    return "ya_marcado"  # replay: ya se alertó
                session.add(
                    AuditLog(
                        tenant_id=referidor,
                        actor=ACTOR,
                        action="referido_pago_revertido_tras_otorgar",
                        input={"referral_id": str(referral_id), "pago_id": str(pago_id)},
                        output={
                            "estado": "otorgado",
                            "marca": MARCA_REVERSA_TRAS_OTORGAR,
                            "regalo_referido_estado_antes": regalo_antes,
                        },
                    )
                )
                alertar = True
                resultado = "marcado"
            else:
                return "ya_resuelto"
    if alertar:
        from core.shared.alerts import send_alert

        log.error("referral_reversa_tras_otorgar", referral_id=str(referral_id), tenant_id=str(referidor))
        metricas.referido_reversa_tras_otorgar()
        # Fuera de la transacción y solo si la marca entró: un replay no repite la alerta.
        await send_alert(
            "Referido revertido después de otorgarse",
            f"Referido {referral_id} (negocio {referidor}): el proveedor revirtió el pago {pago_id} de plan que calificó "
            "al referido, y el regalo ya se había otorgado. Los créditos no se descuentan solos (no hay abonos "
            "negativos): revisarlo a mano.",
            severity="critical",
        )
    return resultado


# ------------------------------------------------------------------ calificación
@dataclass
class _Contexto:
    fila: Referral
    config: dict[str, Any]
    pago: SubscriptionPayment | None = None
    detalle: dict[str, Any] = field(default_factory=dict)


async def _pago_que_califica(referido: uuid.UUID, proveedores: list[str]) -> SubscriptionPayment | None:
    """El primer pago de plan del negocio que cumple todo (ADR-0214 §5): aprobado, no revertido, con monto y de un
    proveedor que califica. Un pago revertido (`revertido_en`, HU-REF-09) no califica aunque siga `aprobado`."""
    async with tenant_scope(referido):
        async with get_session() as session:
            return (
                await session.execute(
                    select(SubscriptionPayment)
                    .where(
                        SubscriptionPayment.tenant_id == referido,
                        SubscriptionPayment.concepto == "plan",
                        SubscriptionPayment.status == "aprobado",
                        SubscriptionPayment.revertido_en.is_(None),
                        SubscriptionPayment.amount_cop > 0,
                        SubscriptionPayment.provider.in_(proveedores),
                        SubscriptionPayment.deleted_at.is_(None),
                    )
                    .order_by(SubscriptionPayment.paid_at.asc().nulls_last(), SubscriptionPayment.created_at.asc(), SubscriptionPayment.id)
                    .limit(1)
                )
            ).scalar_one_or_none()


async def _admin_de_evento_manual(referido: uuid.UUID) -> uuid.UUID | None:
    """La cuenta del alta manual viaja en el evento `negocio_completado` (no hay `ProvisioningRequest`)."""
    async with tenant_scope(referido):
        async with get_session() as session:
            payload = (
                await session.execute(
                    select(DomainEvent.payload).where(
                        DomainEvent.tenant_id == referido,
                        DomainEvent.topic == ON_NEGOCIO_COMPLETADO,
                        DomainEvent.dedupe_key == f"negocio_completado:{referido}",
                    )
                )
            ).scalar_one_or_none()
    return _uuid((payload or {}).get("admin_id"))


async def _cuentas(admin_ids: set[uuid.UUID]) -> tuple[frozenset[uuid.UUID], frozenset[str]]:
    """Las cuentas vivas y las huellas de su correo (el mismo `huella_del_correo` del alta)."""
    if not admin_ids:
        return frozenset(), frozenset()
    async with get_session() as session:
        correos = (await session.execute(select(Admin.email).where(Admin.id.in_(admin_ids)))).scalars().all()
    # Mismo criterio que `correo_valido` del alta (sin importarlo: contrato `antiabuso-sin-alta`): recortado y en minúsculas.
    huellas = {huella_del_correo(c) for c in (str(e or "").strip().lower() for e in correos) if c}
    return frozenset(admin_ids), frozenset(huellas)


async def _owners(negocio: uuid.UUID) -> set[uuid.UUID]:
    async with get_session() as session:
        filas = (
            await session.execute(select(TenantUser.admin_id).where(TenantUser.tenant_id == negocio, TenantUser.role == "owner"))
        ).scalars().all()
    return set(filas)


async def _senales_del_alta(
    vendedor: uuid.UUID | None, negocio: uuid.UUID, *, evento_manual: bool, referencia: str | None = None
) -> SenalesDelAlta:
    """Cuentas, correos y huellas `tel:`/`doc:` de un negocio según su alta. Un alta manual no tiene pedido: solo
    cuentas y correos. Un negocio dado de alta a mano sin cuenta conocida simplemente aporta menos señales."""
    from core.db.models import ProvisioningRequest

    admin_ids = await _owners(negocio)
    correos: set[str] = set()
    huellas: set[str] = set()
    if evento_manual and (admin := await _admin_de_evento_manual(negocio)) is not None:
        admin_ids.add(admin)
    if vendedor is not None:
        async with tenant_scope(vendedor):
            async with get_session() as session:
                registros = (
                    await session.execute(
                        select(ProvisioningRequest).where(
                            ProvisioningRequest.tenant_id == vendedor,
                            # `negocio_tenant_id` se fija DESPUÉS de emitir `negocio_completado`: si el evento llega en ese
                            # hueco, la referencia del alta (guardada en la fila) encuentra igual el pedido.
                            or_(
                                ProvisioningRequest.negocio_tenant_id == negocio,
                                ProvisioningRequest.referencia == referencia if referencia else false(),
                            ),
                            ProvisioningRequest.deleted_at.is_(None),
                        )
                    )
                ).scalars().all()
            for registro in registros:
                detalle = registro.detalle or {}
                if (cuenta := _uuid((detalle.get("owner") or {}).get("admin_id"))) is not None:
                    admin_ids.add(cuenta)
                if detalle.get("correo"):
                    correos.add(str(detalle["correo"]))
                pedido = await pedido_de_alta(vendedor, registro.referencia)
                if pedido is not None:
                    huellas.update(h for h in (pedido.huellas or []) if h.startswith(("tel:", "doc:")))
    cuentas, de_cuentas = await _cuentas(admin_ids)
    return SenalesDelAlta(admin_ids=cuentas, correos=frozenset(correos) | de_cuentas, huellas=frozenset(huellas))


async def evaluar_calificacion(referral_id: uuid.UUID, referidor: uuid.UUID) -> str:
    """Califica al referido si ya hay un pago que cumple. Idempotente. Devuelve el resultado (para logs y tests):
    `en_espera | rechazado | ya_resuelto | sin_pago | programa_apagado | no_encontrado | sobre_techo`."""
    async with tenant_scope(referidor):
        async with get_session() as session:
            fila = (
                await session.execute(select(Referral).where(Referral.tenant_id == referidor, Referral.id == referral_id))
            ).scalar_one_or_none()
    if fila is None:
        return "no_encontrado"
    if fila.estado != "atribuido":
        return "ya_resuelto"

    vendedor = await _vendedor_del_programa()
    if vendedor is None:
        log.warning("referral_sin_vendedor", referral_id=str(referral_id))
        return "programa_apagado"
    config = await programa.leer(vendedor)
    if not config["activo"]:
        return "programa_apagado"

    pago = await _pago_que_califica(fila.referido_tenant_id, list(config["proveedores_que_califican"]))
    if pago is None:
        return "sin_pago"

    regla = decidir_antiabuso(
        await _senales_del_alta(vendedor, fila.referido_tenant_id, evento_manual=fila.via == "manual", referencia=None if fila.via == "manual" else fila.alta_referencia),
        await _senales_del_alta(vendedor, referidor, evento_manual=False),
    )
    if regla is not None:
        return await _rechazar(fila, regla, pago.id)
    montos = recompensa_del_plan(config, pago.plan_id)
    if montos is None:
        return await _rechazar(fila, MOTIVO_PLAN_SIN_RECOMPENSA, pago.id)
    if max(montos) > programa.techo_recompensa():
        # La configuración guardada quedó sobre el techo duro (bajó el entorno): no se congela un abono así.
        log.error("referral_recompensa_sobre_techo", referral_id=str(referral_id), plan_id=pago.plan_id)
        return "sobre_techo"
    return await _congelar(fila, pago, config, montos)


async def _congelar(fila: Referral, pago: SubscriptionPayment, config: dict[str, Any], montos: tuple[int, int]) -> str:
    """atribuido → en_espera: congela plan, montos, espera, versión y `libera_en`; notifica y audita en la misma sesión."""
    ahora = datetime.now(UTC)
    espera = int(config["espera_dias"])
    libera_en = ahora + timedelta(days=espera)
    async with tenant_scope(fila.tenant_id):
        async with get_session() as session:
            bloqueada = (
                await session.execute(
                    select(Referral.estado).where(Referral.tenant_id == fila.tenant_id, Referral.id == fila.id).with_for_update()
                )
            ).scalar_one_or_none()
            if bloqueada != "atribuido":
                return "ya_resuelto"
            hecho = await session.execute(
                update(Referral)
                .where(Referral.tenant_id == fila.tenant_id, Referral.id == fila.id, Referral.estado == "atribuido")
                .values(
                    estado="en_espera",
                    pago_id=pago.id,
                    plan_id=pago.plan_id,
                    recompensa_referidor=montos[0],
                    recompensa_referido=montos[1],
                    espera_dias=espera,
                    config_version=int(config["version"]),
                    calificado_en=ahora,
                    libera_en=libera_en,
                )
            )
            if hecho.rowcount != 1:
                return "ya_resuelto"
            await notify(session, fila.tenant_id, referido_calificado(fila.id, libera_en, espera))
            session.add(
                AuditLog(
                    tenant_id=fila.tenant_id,
                    actor=ACTOR,
                    action="referido_calificado",
                    input={"referral_id": str(fila.id), "pago_id": str(pago.id), "plan_id": pago.plan_id},
                    output={"estado": "en_espera", "libera_en": libera_en.isoformat(), "config_version": int(config["version"])},
                )
            )
    log.info("referral_calificado", referral_id=str(fila.id), plan_id=pago.plan_id, espera_dias=espera)
    metricas.referido_transicion("en_espera")
    return "en_espera"


async def _rechazar(fila: Referral, regla: str, pago_id: uuid.UUID) -> str:
    """atribuido → rechazado con el motivo público genérico. El trigger de 0164 no deja escribir `pago_id` al
    rechazar (no es un congelado de ese cierre): el pago queda en la auditoría."""
    async with tenant_scope(fila.tenant_id):
        async with get_session() as session:
            bloqueada = (
                await session.execute(
                    select(Referral.estado).where(Referral.tenant_id == fila.tenant_id, Referral.id == fila.id).with_for_update()
                )
            ).scalar_one_or_none()
            if bloqueada != "atribuido":
                return "ya_resuelto"
            hecho = await session.execute(
                update(Referral)
                .where(Referral.tenant_id == fila.tenant_id, Referral.id == fila.id, Referral.estado == "atribuido")
                .values(estado="rechazado", motivo_codigo=regla, motivo_publico=MOTIVO_PUBLICO)
            )
            if hecho.rowcount != 1:
                return "ya_resuelto"
            session.add(
                AuditLog(
                    tenant_id=fila.tenant_id,
                    actor=ACTOR,
                    action="referido_rechazado",
                    input={"referral_id": str(fila.id), "pago_id": str(pago_id)},
                    output={"estado": "rechazado", "motivo_codigo": regla},
                )
            )
    log.warning("referral_rechazado", referral_id=str(fila.id), regla=regla)
    metricas.referido_transicion("rechazado", regla)
    if regla != MOTIVO_PLAN_SIN_RECOMPENSA:
        metricas.referido_antiabuso(regla)
    return "rechazado"


__all__ = [
    "MOTIVO_PUBLICO",
    "SenalesDelAlta",
    "aplicar_reversa",
    "decidir_antiabuso",
    "evaluar_calificacion",
    "normalizar_codigo",
    "on_negocio_completado",
    "on_plan_payment_applied",
    "on_plan_payment_reversed",
    "recompensa_del_plan",
]
