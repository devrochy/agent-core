"""Suscripciones de plazo fijo con identidad por referencia (HU-INMO-08, ADR-0160 y su adenda).

Un contrato (arriendo, cuota de crédito, matrícula) cobra un valor con inicio, día de pago y fin. No es una
inscripción a un plan: no pasa por `inscripcion.inscribir`, no tiene plan del catálogo ni cobro de inscripción,
y el cliente no lo pausa, cancela ni cambia por chat (`autogestion=false`). Nace `activa`: el contrato ya se
firmó. El cron de cargos lo cobra como a cualquier suscripción, hasta `fin`.

- La identidad es `(negocio, referencia)` (único parcial entre las no canceladas). Repetir la llamada con los
  mismos datos devuelve el mismo contrato; con otros datos, `contrato_distinto`.
- Lock: advisory por (negocio, referencia) y luego la suscripción: el mismo orden del resto del pack.
- `inscripcion._vivas_del_cliente` NO ve los contratos: un cliente con un arriendo puede contratar un plan.
- El valor programado reutiliza `cambio_programado` con la forma `{valor_periodo, desde}` (sin `plan_id`).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select, text

from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from core.subscriptions import SubscriptionError, SubscriptionView
from pack_subscriptions.capability import _config, _emitir_activada, _view
from pack_subscriptions.gestion import exigir_gestion
from pack_subscriptions.models import Subscription, SubscriptionCharge
from pack_subscriptions.periodos import PERIODICIDADES, sumar_periodo

log = get_logger(__name__)

PLUGIN_ID = "pack_subscriptions"
_MAX_REFERENCIA = 200
_MAX_CONCEPTO = 200


def _momento(valor: Any, campo: str) -> datetime:
    """Una fecha (o `datetime` o ISO) como instante UTC. Una fecha pelada es el mediodía UTC: cae el mismo día
    del calendario en cualquier zona de América."""
    if isinstance(valor, datetime):
        return valor if valor.tzinfo else valor.replace(tzinfo=UTC)
    if isinstance(valor, date):
        return datetime(valor.year, valor.month, valor.day, 12, 0, tzinfo=UTC)
    try:
        texto = str(valor).strip()
        parsed = datetime.fromisoformat(texto)
    except (TypeError, ValueError):
        raise SubscriptionError(f"La fecha «{campo}» no es válida.", code="contrato_invalido") from None
    if len(texto) <= 10:
        return datetime(parsed.year, parsed.month, parsed.day, 12, 0, tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def primer_cobro(inicio: datetime, dia_pago: int) -> datetime:
    """Primer vencimiento: el `dia_pago` del mes de `inicio`, o el del mes siguiente si ya pasó (el último día del
    mes cuando el mes no tiene ese día; el día de pago se conserva como ancla)."""
    import calendar

    def en(anio: int, mes: int) -> datetime:
        dia = min(dia_pago, calendar.monthrange(anio, mes)[1])
        return inicio.replace(year=anio, month=mes, day=dia, hour=12, minute=0, second=0, microsecond=0)

    candidato = en(inicio.year, inicio.month)
    if candidato.date() >= inicio.date():
        return candidato
    mes = inicio.month % 12 + 1
    return en(inicio.year + (1 if inicio.month == 12 else 0), mes)


def _validar(
    *, referencia: str, concepto: str, valor: Any, moneda: str, periodicidad: str, dia_pago: Any, pack_duenio: str
) -> tuple[str, str, Decimal, str, int]:
    ref = " ".join(str(referencia or "").split())
    if not ref or len(ref) > _MAX_REFERENCIA:
        raise SubscriptionError("La referencia del contrato es obligatoria.", code="contrato_invalido")
    if not str(pack_duenio or "").strip():
        raise SubscriptionError("Falta el pack dueño del contrato.", code="contrato_invalido")
    if periodicidad not in PERIODICIDADES:
        raise SubscriptionError("La periodicidad no es válida.", code="contrato_invalido")
    try:
        monto = Decimal(str(valor))
    except (InvalidOperation, ValueError):
        raise SubscriptionError("El valor del contrato no es válido.", code="contrato_invalido") from None
    if not monto.is_finite() or monto <= 0:
        raise SubscriptionError("El valor del contrato debe ser mayor que cero.", code="contrato_invalido")
    if isinstance(dia_pago, bool) or not isinstance(dia_pago, int) or not 1 <= dia_pago <= 31:
        raise SubscriptionError("El día de pago debe estar entre 1 y 31.", code="contrato_invalido")
    divisa = str(moneda or "").strip().upper()
    if len(divisa) != 3 or not divisa.isalpha():
        raise SubscriptionError("La moneda no es válida.", code="contrato_invalido")
    texto = " ".join(str(concepto or "").split())[:_MAX_CONCEPTO] or "Contrato"
    return ref, texto, monto, divisa, dia_pago


async def _bloquear(session, referencia: str) -> None:  # type: ignore[no-untyped-def]
    await session.execute(
        text("select pg_advisory_xact_lock(hashtextextended(:clave, 0))"),
        {"clave": f"{PLUGIN_ID}:contrato:{get_current_tenant_id()}:{referencia}"},
    )


async def _existente(session, referencia: str) -> Subscription | None:  # type: ignore[no-untyped-def]
    return (
        await session.execute(
            select(Subscription)
            .where(
                Subscription.tenant_id == get_current_tenant_id(),
                Subscription.referencia_externa == referencia,
                Subscription.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()


def _mismo(sub: Subscription, datos: dict[str, Any]) -> bool:
    return (
        sub.customer_id == datos["customer_id"]
        and sub.valor_periodo == datos["valor"]
        and sub.moneda == datos["moneda"]
        and sub.periodicidad == datos["periodicidad"]
        and sub.dia_ancla == datos["dia_pago"]
        and sub.fecha_alta == datos["inicio"]
        and sub.fin == datos["fin"]
        and sub.autogestion == datos["autogestion"]
        and sub.pack_duenio == datos["pack_duenio"]
    )


async def crear(
    *,
    customer_id: uuid.UUID,
    referencia: str,
    concepto: str,
    valor: Any,
    inicio: Any,
    dia_pago: int,
    fin: Any = None,
    moneda: str = "COP",
    periodicidad: str = "mensual",
    cobrar_periodo_inicial: bool = False,
    autogestion: bool = False,
    pack_duenio: str,
) -> SubscriptionView:
    """Crea la suscripción del contrato `referencia` (o devuelve la que ya existe con los mismos datos).

    `cobrar_periodo_inicial=False` (por defecto): el primer cargo lo genera el cron según los días de anticipación
    del negocio y el período NO se da por pagado. `True`: el cargo del primer vencimiento se crea ya, con su link y su
    aviso, sin esperar al cron. Nunca se da un período por pagado: un pago por otro canal es `registrar_pago_externo`."""
    ref, texto, monto, divisa, dia = _validar(
        referencia=referencia, concepto=concepto, valor=valor, moneda=moneda, periodicidad=periodicidad,
        dia_pago=dia_pago, pack_duenio=pack_duenio,
    )
    desde = _momento(inicio, "inicio")
    hasta = _momento(fin, "fin") if fin is not None else None
    # Un contrato que se registra tarde arranca en el período en curso: no se cobran meses atrasados de golpe.
    primero = primer_cobro(max(desde, datetime.now(UTC)), dia)
    if hasta is not None and hasta.date() < desde.date():
        raise SubscriptionError("El fin del contrato es anterior a su inicio.", code="contrato_invalido")
    if hasta is not None and primero > hasta:
        raise SubscriptionError("El contrato termina antes de su primer cobro.", code="contrato_invalido")
    datos = {
        "customer_id": customer_id, "valor": monto, "moneda": divisa, "periodicidad": periodicidad,
        "dia_pago": dia, "inicio": desde, "fin": hasta, "autogestion": bool(autogestion),
        "pack_duenio": pack_duenio.strip(),
    }
    config = await _config()
    from pack_subscriptions.inscripcion import _cliente_del_negocio, _siguiente_numero

    await _cliente_del_negocio(customer_id)  # `customer_id` no tiene FK: tiene que ser del negocio

    cargo_inicial: SubscriptionCharge | None = None
    async with get_session() as session:
        await _bloquear(session, ref)
        previa = await _existente(session, ref)
        if previa is not None:
            if previa.estado == "cancelada":
                raise SubscriptionError(
                    "Ese contrato ya se canceló: una referencia no se reutiliza.", code="contrato_cancelado"
                )
            if not _mismo(previa, datos):
                raise SubscriptionError(
                    "Esa referencia ya tiene un contrato con otros datos.", code="contrato_distinto"
                )
            return {**_view(previa), "contrato": "repetido"}
        sub = Subscription(
            tenant_id=get_current_tenant_id(),
            customer_id=customer_id,
            plan_id=None,
            numero_publico=await _siguiente_numero(session, config.prefijo_numero),
            origen="panel",
            concepto=texto,
            estado="activa",
            valor_periodo=monto,
            moneda=divisa,
            periodicidad=periodicidad,
            dia_ancla=dia,
            referencia_externa=ref,
            plazo_fijo=True,
            autogestion=datos["autogestion"],
            pack_duenio=datos["pack_duenio"],
            fin=hasta,
            fecha_alta=desde,
            periodo_actual_inicio=primero,
            proximo_cargo=primero,
        )
        session.add(sub)
        await session.flush()
        if cobrar_periodo_inicial:
            from core.payments import capacidad_de_pagos
            from pack_subscriptions.jobs import generar_cargo_de

            cargo_inicial = await generar_cargo_de(
                session, sub.tenant_id, sub, datetime.now(UTC), cap=await capacidad_de_pagos(), config=config
            )
        await _emitir_activada(session, sub, cambio=False, monto_cobrado=None)
        vista = {**_view(sub), "contrato": "nuevo"}
    log.info(
        "subs_contrato_creado",
        subscription_id=vista["subscription_id"],
        numero_publico=vista["numero_publico"],
        con_cargo_inicial=cargo_inicial is not None,
    )
    return vista  # type: ignore[return-value]


async def programar_valor(
    subscription_id: uuid.UUID, *, valor: Any, desde: Any, solicitante: str
) -> SubscriptionView:
    """Nuevo valor del período desde `desde`, sin prorrateo: los cargos que empiezan en esa fecha o después lo usan.
    Guarda `cambio_programado={valor_periodo, desde}` (sin `plan_id`); el cron lo aplica al generar el cargo."""
    try:
        monto = Decimal(str(valor))
    except (InvalidOperation, ValueError):
        raise SubscriptionError("El valor no es válido.", code="contrato_invalido") from None
    if not monto.is_finite() or monto <= 0:
        raise SubscriptionError("El valor debe ser mayor que cero.", code="contrato_invalido")
    momento = _momento(desde, "desde")
    async with get_session() as session:
        sub = (
            await session.execute(
                select(Subscription)
                .where(
                    Subscription.tenant_id == get_current_tenant_id(),
                    Subscription.id == subscription_id,
                    Subscription.deleted_at.is_(None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if sub is None or sub.estado == "cancelada":
            raise SubscriptionError("La suscripción no existe o está cancelada.", code="suscripcion_no_encontrada")
        if not sub.plazo_fijo:
            raise SubscriptionError("Solo un contrato de plazo fijo programa su valor.", code="no_es_contrato")
        exigir_gestion(sub, actor="", solicitante=solicitante)
        if sub.fin is not None and momento > sub.fin:
            raise SubscriptionError("El nuevo valor empieza después del fin del contrato.", code="contrato_invalido")
        sub.cambio_programado = {"valor_periodo": str(monto), "desde": momento.isoformat()}
        await session.flush()
        return _view(sub)


async def finalizar_vencidos(session, tenant_id: uuid.UUID, ahora: datetime) -> int:  # type: ignore[no-untyped-def]
    """Un contrato que ya pasó su `fin` y no tiene cobros pendientes termina: `cancelada`, motivo `fin_de_plazo`.
    No cuenta más como vivo (MRR, `sub_consultar`). Un cargo impago lo mantiene vivo para su cobro."""
    pendientes = (
        select(SubscriptionCharge.id)
        .where(
            SubscriptionCharge.tenant_id == tenant_id,
            SubscriptionCharge.subscription_id == Subscription.id,
            SubscriptionCharge.estado == "pendiente",
            SubscriptionCharge.deleted_at.is_(None),
        )
        .exists()
    )
    subs = (
        await session.execute(
            select(Subscription)
            .where(
                Subscription.tenant_id == tenant_id,
                Subscription.plazo_fijo.is_(True),
                Subscription.estado.in_(("activa", "vencida")),
                Subscription.deleted_at.is_(None),
                Subscription.fin.isnot(None),
                Subscription.fin < ahora,
                Subscription.proximo_cargo.is_(None),
                ~pendientes,
            )
            .with_for_update(skip_locked=True)
        )
    ).scalars().all()
    for sub in subs:
        sub.estado = "cancelada"
        sub.motivo_cancelacion = "fin_de_plazo"
        sub.fecha_cancelacion = ahora
    return len(subs)


def aplicar_valor_programado(sub: Subscription, inicio: datetime) -> bool:
    """Si hay un valor programado que ya rige para el período que empieza en `inicio`, lo aplica (sin prorrateo)."""
    cambio = sub.cambio_programado or {}
    if not cambio.get("valor_periodo") or "plan_id" in cambio:
        return False
    desde = cambio.get("desde")
    if not desde or datetime.fromisoformat(desde) > inicio:
        return False
    sub.valor_periodo = Decimal(str(cambio["valor_periodo"]))
    sub.cambio_programado = None
    return True


__all__ = ["aplicar_valor_programado", "crear", "finalizar_vencidos", "primer_cobro", "programar_valor", "sumar_periodo"]
