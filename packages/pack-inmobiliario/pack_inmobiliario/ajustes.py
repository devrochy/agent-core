"""Incremento anual del canon (HU-INMO-24, ADR-0156 §8, ADR-0160, Ley 820 de 2003 art. 20).

Un contrato cumple su aniversario cada 12 meses (desde su inicio o desde el último incremento aplicado o descartado). El cron
diario `procesar_ajustes` recorre cada negocio con cuatro pasos, en este orden:

1. `proponer`: crea el ajuste `propuesto` con el canon nuevo y su tope, calculados por el servidor (nunca por el modelo).
2. `aprobar_automaticos`: solo si el negocio no exige aprobación (`incremento_requiere_aprobacion = false`). Por defecto
   aprueba un asesor desde el panel (`aprobar`, P-28).
3. `notificar`: el aviso ESCRITO al arrendatario, por el outbox (aviso declarado `inmobiliario.canon_ajuste_notificado`). Sin
   aviso con `aviso_incremento_dias` de anticipación el ajuste no se aplica: si ya es tarde, la fecha efectiva se corre.
4. `programar_notificados`: el valor nuevo se programa en la suscripción (`core.subscriptions.programar_valor`: sin prorrateo,
   lo usan los cargos que empiezan en la fecha efectiva o después) en cuanto el ajuste queda notificado, NO al llegar la fecha:
   pack-subscriptions genera el cargo unos días antes de cada cobro y uno posterior a la fecha saldría con el valor viejo.
   Descartar un ajuste notificado reprograma el valor anterior.
5. `aplicar`: llegada la fecha efectiva, cambia el canon del contrato (y reprograma el mismo valor, idempotente).

Reglas legales (design.md «Marco legal», por verificar con el abogado antes de producción, HU-GTM-02):
- Vivienda: un incremento cada 12 meses y nunca por encima del IPC del año calendario anterior a la fecha efectiva
  (`tope = canon × (1 + IPC)`, redondeado hacia abajo). Sin ese IPC cargado no se propone nada.
- Comercial: el tope de vivienda no aplica; se usa la regla pactada (`regla_incremento`, `puntos_adicionales`).

`AjusteCanon.estado` y `Contrato.canon` solo se asignan aquí (lo vigila `tests/test_pack_inmobiliario_contratos_estatico.py`).
Todo lo que viene de fuera es dato (invariante 7): el negocio sale de `tenant_scope`, jamás de un argumento.
"""

from __future__ import annotations

import calendar
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id, tenant_scope
from core.subscriptions import SubscriptionError, capability_del_negocio, programar_valor
from pack_inmobiliario.config import InmobiliarioConfig, config_del_negocio
from pack_inmobiliario.models import AjusteCanon, Contrato, Inmueble

log = get_logger(__name__)

PLUGIN_ID = "pack_inmobiliario"
EVENTO_AVISO = "inmobiliario.canon_ajuste_notificado"
ABIERTOS = ("propuesto", "aprobado", "notificado")
# Con cuántos días antes del límite de aviso se empieza a proponer: tiempo para que un asesor apruebe.
MARGEN_APROBACION_DIAS = 30
CENTAVO = Decimal("0.01")


class AjusteError(Exception):
    """Rechazo de negocio con un `codigo` estable (la API lo traduce a HTTP)."""

    def __init__(self, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.codigo = codigo


@dataclass(frozen=True)
class AjusteVista:
    id: uuid.UUID
    contrato_id: uuid.UUID
    canon_anterior: Decimal
    canon_nuevo: Decimal
    ipc_aplicado: Decimal | None
    tope_calculado: Decimal | None
    fecha_efectiva: date
    estado: str
    aprobado_por: uuid.UUID | None
    aprobado_at: datetime | None
    notificado_at: datetime | None
    aplicado_at: datetime | None
    created_at: datetime


def _vista(a: AjusteCanon) -> AjusteVista:
    return AjusteVista(
        id=a.id,
        contrato_id=a.contrato_id,
        canon_anterior=a.canon_anterior,
        canon_nuevo=a.canon_nuevo,
        ipc_aplicado=a.ipc_aplicado,
        tope_calculado=a.tope_calculado,
        fecha_efectiva=a.fecha_efectiva,
        estado=a.estado,
        aprobado_por=a.aprobado_por,
        aprobado_at=a.aprobado_at,
        notificado_at=a.notificado_at,
        aplicado_at=a.aplicado_at,
        created_at=a.created_at,
    )


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


def _hoy() -> date:
    return datetime.now(UTC).date()


# ---------------------------------------------------------------------------------------------------- fechas
def sumar_meses(d: date, meses: int) -> date:
    """`d` más `meses`, con el día recortado al último del mes (29 de febrero → 28)."""
    indice = d.year * 12 + (d.month - 1) + meses
    anio, mes = divmod(indice, 12)
    return date(anio, mes + 1, min(d.day, calendar.monthrange(anio, mes + 1)[1]))


def siguiente_dia_de_pago(desde: date, dia_pago: int) -> date:
    """La primera fecha igual o posterior a `desde` que cae en el día de pago (recortado en meses cortos)."""
    for mes in range(0, 3):
        base = sumar_meses(desde.replace(day=1), mes)
        candidata = base.replace(day=min(dia_pago, calendar.monthrange(base.year, base.month)[1]))
        if candidata >= desde:
            return candidata
    raise AssertionError("inalcanzable: en tres meses siempre cae un día de pago")


# ---------------------------------------------------------------------------------------------------- cálculo
@dataclass(frozen=True)
class Calculo:
    canon_nuevo: Decimal
    tope: Decimal | None
    ipc: Decimal | None


def ipc_del_anio(config: InmobiliarioConfig, anio: int) -> Decimal | None:
    """El IPC (en %) del año calendario `anio` cargado por el negocio, o None."""
    bruto = config.ipc_por_anio.get(str(anio))
    if bruto is None:
        return None
    valor = Decimal(str(bruto))
    return valor if valor.is_finite() and valor >= 0 else None


def _abajo(valor: Decimal) -> Decimal:
    return valor.quantize(CENTAVO, rounding=ROUND_DOWN)


def calcular(
    *, uso: str, regla: str, puntos: Decimal, canon: Decimal, ipc: Decimal | None
) -> Calculo | None:
    """El canon nuevo según la regla pactada y, en vivienda, acotado por el tope legal. Devuelve None si no hay nada que
    proponer: regla `ninguno`, falta el IPC que la regla o el tope necesitan, o el resultado no sube el canon.

    Redondea siempre hacia abajo: así `canon_nuevo ≤ tope` aunque el cociente tenga más decimales."""
    if regla == "ninguno":
        return None
    if regla in ("ipc", "ipc_mas_puntos") and ipc is None:
        return None
    if uso == "vivienda" and ipc is None:
        return None  # sin IPC no se puede verificar el tope legal
    if regla == "ipc":
        porcentaje = ipc or Decimal(0)
    elif regla == "ipc_mas_puntos":
        porcentaje = (ipc or Decimal(0)) + puntos
    else:  # fijo_pct
        porcentaje = puntos
    pactado = _abajo(canon * (1 + porcentaje / 100))
    tope = _abajo(canon * (1 + (ipc or Decimal(0)) / 100)) if uso == "vivienda" else None
    nuevo = min(pactado, tope) if tope is not None else pactado
    if nuevo <= canon:
        return None
    return Calculo(canon_nuevo=nuevo, tope=tope, ipc=ipc)


# ---------------------------------------------------------------------------------------------------- proponer
async def proponer(hoy: date | None = None) -> int:
    """Propone el incremento de los contratos vigentes que llegan a su aniversario. Negocio actual. Devuelve cuántos creó."""
    tenant_id = _tenant()
    dia = hoy or _hoy()
    config = await config_del_negocio()
    creados = 0
    async with get_session() as session:
        contratos = list(
            (
                await session.execute(
                    select(Contrato).where(
                        Contrato.tenant_id == tenant_id,
                        Contrato.estado == "vigente",
                        Contrato.suscripcion_id.is_not(None),
                        Contrato.regla_incremento != "ninguno",
                        Contrato.deleted_at.is_(None),
                    )
                )
            ).scalars()
        )
    for contrato in contratos:
        try:
            if await _proponer_uno(contrato.id, dia, config):
                creados += 1
        except Exception as exc:
            log.error("inmobiliario_ajuste_propuesta_fallo", contrato_id=str(contrato.id), error=type(exc).__name__)
    return creados


async def _proponer_uno(contrato_id: uuid.UUID, hoy: date, config: InmobiliarioConfig) -> bool:
    tenant_id = _tenant()
    async with get_session() as session:
        c = (
            await session.execute(
                select(Contrato)
                .where(
                    Contrato.tenant_id == tenant_id,
                    Contrato.id == contrato_id,
                    Contrato.estado == "vigente",
                    Contrato.deleted_at.is_(None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if c is None:
            return False
        abierto = (
            await session.execute(
                select(AjusteCanon.id).where(
                    AjusteCanon.tenant_id == tenant_id,
                    AjusteCanon.contrato_id == c.id,
                    AjusteCanon.estado.in_(ABIERTOS),
                )
            )
        ).first()
        if abierto is not None:
            return False
        # El ciclo arranca en el último incremento aplicado o descartado (un descarte cierra el ciclo: no se vuelve a
        # proponer hasta el aniversario siguiente) y, sin ninguno, en el inicio del contrato.
        ultimo = (
            await session.execute(
                select(func.max(AjusteCanon.fecha_efectiva)).where(
                    AjusteCanon.tenant_id == tenant_id,
                    AjusteCanon.contrato_id == c.id,
                    AjusteCanon.estado.in_(("aplicado", "descartado")),
                )
            )
        ).scalar_one()
        aniversario = sumar_meses(ultimo or c.fecha_inicio, 12)
        if hoy < aniversario - timedelta(days=config.aviso_incremento_dias + MARGEN_APROBACION_DIAS):
            return False
        # Un contrato vencido o ya aplicado a su aniversario no tiene incremento pendiente; el aviso exige anticipación.
        efectiva = siguiente_dia_de_pago(
            max(aniversario, hoy + timedelta(days=config.aviso_incremento_dias)), c.dia_pago
        )
        if c.fecha_fin is not None and efectiva > c.fecha_fin:
            return False
        calculo = calcular(
            uso=c.uso,
            regla=c.regla_incremento,
            puntos=c.puntos_adicionales,
            canon=c.canon,
            ipc=ipc_del_anio(config, efectiva.year - 1),
        )
        if calculo is None:
            log.info("inmobiliario_ajuste_sin_calculo", contrato_id=str(c.id), anio_ipc=efectiva.year - 1)
            return False
        session.add(
            AjusteCanon(
                tenant_id=tenant_id,
                contrato_id=c.id,
                canon_anterior=c.canon,
                canon_nuevo=calculo.canon_nuevo,
                ipc_aplicado=calculo.ipc,
                tope_calculado=calculo.tope,
                fecha_efectiva=efectiva,
            )
        )
        try:
            await session.flush()
        except IntegrityError as exc:
            if "uq_pack_inmobiliario_ajustes_canon_aniversario" in str(exc.orig):
                return False  # otro proceso propuso el mismo aniversario
            raise
        return True


# ---------------------------------------------------------------------------------------------------- aprobar / descartar
async def _bloquear(session: Any, tenant_id: uuid.UUID, ajuste_id: uuid.UUID) -> AjusteCanon:
    ajuste = (
        await session.execute(
            select(AjusteCanon)
            .where(AjusteCanon.tenant_id == tenant_id, AjusteCanon.id == ajuste_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if ajuste is None:
        raise AjusteError("ajuste_inexistente", "El ajuste no existe en este negocio.")
    return ajuste


async def aprobar(ajuste_id: uuid.UUID, *, aprobado_por: uuid.UUID | None) -> AjusteVista:
    """Un asesor aprueba el incremento propuesto. `aprobado_por` es el administrador (None solo en la aprobación automática)."""
    tenant_id = _tenant()
    async with get_session() as session:
        a = await _bloquear(session, tenant_id, ajuste_id)
        if a.estado != "propuesto":
            raise AjusteError("ajuste_no_propuesto", "Solo un ajuste propuesto se aprueba.")
        a.estado = "aprobado"
        a.aprobado_por = aprobado_por
        a.aprobado_at = datetime.now(UTC)
        await session.flush()
        return _vista(a)


async def descartar(ajuste_id: uuid.UUID) -> AjusteVista:
    """Descarta un ajuste que todavía no se aplicó (también uno ya notificado: el aviso ya salió y el asesor debe avisar
    por su cuenta al arrendatario). Un ajuste notificado ya programó su valor en la suscripción: se reprograma el anterior.
    Cierra el ciclo: no se vuelve a proponer hasta el aniversario siguiente."""
    tenant_id = _tenant()
    async with get_session() as session:
        a = await _bloquear(session, tenant_id, ajuste_id)
        if a.estado not in ABIERTOS:
            raise AjusteError("ajuste_no_abierto", "Solo un ajuste sin aplicar se descarta.")
        compensar = a.estado == "notificado"
        contrato_id, anterior, desde = a.contrato_id, a.canon_anterior, a.fecha_efectiva
    if compensar:
        await _programar(contrato_id, anterior, desde)
    async with get_session() as session:
        a = await _bloquear(session, tenant_id, ajuste_id)
        if a.estado in ABIERTOS:
            a.estado = "descartado"
        await session.flush()
        return _vista(a)


async def _programar(contrato_id: uuid.UUID, valor: Decimal, desde: date) -> bool:
    """Programa `valor` desde `desde` en la suscripción del contrato. Idempotente. False si el contrato ya no cobra."""
    tenant_id = _tenant()
    async with get_session() as session:
        suscripcion_id = (
            await session.execute(
                select(Contrato.suscripcion_id).where(
                    Contrato.tenant_id == tenant_id,
                    Contrato.id == contrato_id,
                    Contrato.estado == "vigente",
                    Contrato.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
    if suscripcion_id is None:
        return False
    capacidad = await capability_del_negocio(tenant_id)
    try:
        programada = (
            await programar_valor(capacidad, suscripcion_id, valor=valor, desde=desde, solicitante=PLUGIN_ID)
            if capacidad is not None
            else None
        )
    except SubscriptionError as exc:
        raise AjusteError(f"cobro_{exc.code}", exc.message) from exc
    if programada is None:
        raise AjusteError("cobro_no_disponible", "El proveedor de suscripciones no programa el valor del contrato.")
    return True


async def programar_notificados() -> int:
    """Programa el valor de los ajustes notificados (idempotente). Negocio actual."""
    tenant_id = _tenant()
    async with get_session() as session:
        filas = (
            await session.execute(
                select(AjusteCanon.contrato_id, AjusteCanon.canon_nuevo, AjusteCanon.fecha_efectiva).where(
                    AjusteCanon.tenant_id == tenant_id, AjusteCanon.estado == "notificado"
                )
            )
        ).all()
    hechos = 0
    for contrato_id, valor, desde in filas:
        try:
            hechos += int(await _programar(contrato_id, valor, desde))
        except AjusteError as exc:
            log.warning("inmobiliario_ajuste_sin_programar", contrato_id=str(contrato_id), codigo=exc.codigo)
        except Exception as exc:
            log.error("inmobiliario_ajuste_programar_fallo", contrato_id=str(contrato_id), error=type(exc).__name__)
    return hechos


async def aprobar_automaticos() -> int:
    """Si el negocio no exige aprobación, los propuestos pasan solos a aprobados (sin `aprobado_por`)."""
    if (await config_del_negocio()).incremento_requiere_aprobacion:
        return 0
    tenant_id = _tenant()
    async with get_session() as session:
        ids = list(
            (
                await session.execute(
                    select(AjusteCanon.id).where(
                        AjusteCanon.tenant_id == tenant_id, AjusteCanon.estado == "propuesto"
                    )
                )
            ).scalars()
        )
    aprobados = 0
    for ajuste_id in ids:
        try:
            await aprobar(ajuste_id, aprobado_por=None)
            aprobados += 1
        except AjusteError:
            continue
    return aprobados


# ---------------------------------------------------------------------------------------------------- notificar
def _dinero(valor: Decimal, moneda: str) -> str:
    if moneda == "COP":
        # Con centavos se muestran: el aviso escrito nunca redondea hacia un valor distinto del que se cobra.
        texto = f"{valor:,.0f}" if valor == valor.to_integral_value() else f"{valor:,.2f}"
        return "$" + texto.replace(",", "#").replace(".", ",").replace("#", ".")
    return f"{valor:,.2f} {moneda}"


async def notificar(ajuste_id: uuid.UUID, hoy: date | None = None) -> AjusteVista:
    """El aviso escrito al arrendatario, por el outbox y en la MISMA transacción que el cambio de estado: o salen los dos o
    ninguno. Si ya no queda la anticipación configurada, la fecha efectiva se corre al primer día de pago que sí la deje; si
    eso cambia el IPC aplicable o el canon, el ajuste vuelve a `propuesto` para que se apruebe de nuevo."""
    from core.events.outbox import emit_domain

    tenant_id = _tenant()
    dia = hoy or _hoy()
    config = await config_del_negocio()
    from core.events.core_handlers import _whatsapp_conversation_for

    # Un rechazo que además cambia el estado del ajuste se levanta DESPUÉS de cerrar la sesión: salir con excepción la
    # revertiría y el ajuste seguiría `aprobado` y reintentándose cada día.
    rechazo: AjusteError | None = None
    async with get_session() as session:
        a = await _bloquear(session, tenant_id, ajuste_id)
        if a.estado != "aprobado":
            raise AjusteError("ajuste_no_aprobado", "Solo un ajuste aprobado se notifica.")
        fila = (
            await session.execute(
                select(Contrato, Inmueble.codigo)
                .join(
                    Inmueble,
                    (Inmueble.tenant_id == Contrato.tenant_id) & (Inmueble.id == Contrato.inmueble_id),
                )
                .where(
                    Contrato.tenant_id == tenant_id,
                    Contrato.id == a.contrato_id,
                    Contrato.deleted_at.is_(None),
                )
                .with_for_update(of=Contrato)
            )
        ).first()
        if fila is None or fila[0].estado != "vigente":
            a.estado = "descartado"
            rechazo = AjusteError("contrato_no_vigente", "El contrato ya no está vigente: el ajuste se descartó.")
        elif fila[0].canon != a.canon_anterior:
            a.estado = "descartado"
            rechazo = AjusteError("canon_cambio", "El canon del contrato cambió: el ajuste se descartó.")
        else:
            contrato, codigo = fila
            rechazo = _recalcular_si_es_tarde(a, contrato, config, dia)
            if rechazo is None and await _whatsapp_conversation_for(contrato.arrendatario_customer_id) is None:
                # Sin conversación el aviso se descartaría y el ajuste quedaría «notificado» sin aviso escrito: se reintenta
                # cada día y el asesor lo ve en el panel como aprobado sin notificar.
                rechazo = AjusteError("sin_canal_de_aviso", "El arrendatario no tiene una conversación de WhatsApp para avisarle.")
            if rechazo is None:
                await emit_domain(
                    session,
                    tenant_id=tenant_id,
                    topic=EVENTO_AVISO,
                    dedupe_key=f"{EVENTO_AVISO}:{a.id}",
                    payload={
                        "customer_id": str(contrato.arrendatario_customer_id),
                        "ajuste_id": str(a.id),
                        "inmueble": {"codigo": str(codigo or "")},
                        "ajuste": {
                            "canon_anterior": _dinero(a.canon_anterior, contrato.moneda),
                            "canon_nuevo": _dinero(a.canon_nuevo, contrato.moneda),
                            "fecha_efectiva": a.fecha_efectiva.isoformat(),
                        },
                    },
                )
                a.estado = "notificado"
                a.notificado_at = datetime.now(UTC)
        await session.flush()
        vista = _vista(a)
    if rechazo is not None:
        raise rechazo
    return vista


def _recalcular_si_es_tarde(a: AjusteCanon, contrato: Contrato, config: InmobiliarioConfig, dia: date) -> AjusteError | None:
    """Si ya no queda la anticipación del aviso, corre la fecha efectiva; devuelve el rechazo (y deja `a` ya modificado) o None."""
    limite = dia + timedelta(days=config.aviso_incremento_dias)
    if a.fecha_efectiva >= limite:
        return None
    nueva = siguiente_dia_de_pago(limite, contrato.dia_pago)
    if contrato.fecha_fin is not None and nueva > contrato.fecha_fin:
        a.estado = "descartado"
        return AjusteError("aviso_tardio", "Ya no hay tiempo de avisar antes del fin del contrato.")
    calculo = calcular(
        uso=contrato.uso,
        regla=contrato.regla_incremento,
        puntos=contrato.puntos_adicionales,
        canon=contrato.canon,
        ipc=ipc_del_anio(config, nueva.year - 1),
    )
    if calculo is None:
        return AjusteError("ipc_no_cargado", "Falta el IPC del año que corresponde a la nueva fecha efectiva.")
    a.fecha_efectiva = nueva
    a.tope_calculado, a.ipc_aplicado = calculo.tope, calculo.ipc
    if calculo.canon_nuevo == a.canon_nuevo:
        return None
    a.canon_nuevo = calculo.canon_nuevo
    a.estado = "propuesto"
    a.aprobado_por, a.aprobado_at = None, None
    return AjusteError("ajuste_recalculado", "La fecha efectiva se corrió y el canon cambió: hay que aprobarlo de nuevo.")


async def notificar_aprobados(hoy: date | None = None) -> int:
    tenant_id = _tenant()
    async with get_session() as session:
        ids = list(
            (
                await session.execute(
                    select(AjusteCanon.id).where(
                        AjusteCanon.tenant_id == tenant_id, AjusteCanon.estado == "aprobado"
                    )
                )
            ).scalars()
        )
    enviados = 0
    for ajuste_id in ids:
        try:
            await notificar(ajuste_id, hoy)
            enviados += 1
        except AjusteError as exc:
            log.info("inmobiliario_ajuste_sin_notificar", ajuste_id=str(ajuste_id), codigo=exc.codigo)
        except Exception as exc:
            log.error("inmobiliario_ajuste_notificar_fallo", ajuste_id=str(ajuste_id), error=type(exc).__name__)
    return enviados


# ---------------------------------------------------------------------------------------------------- aplicar
async def aplicar(ajuste_id: uuid.UUID, hoy: date | None = None) -> AjusteVista:
    """Llegada la fecha efectiva de un ajuste notificado: programa el valor en la suscripción y cambia el canon del contrato."""
    tenant_id = _tenant()
    dia = hoy or _hoy()
    async with get_session() as session:
        a = await _bloquear(session, tenant_id, ajuste_id)
        if a.estado != "notificado":
            raise AjusteError("ajuste_no_notificado", "Solo un ajuste notificado se aplica: falta el aviso escrito.")
        if a.fecha_efectiva > dia:
            raise AjusteError("ajuste_no_vence", "Todavía no llega la fecha efectiva del ajuste.")
        contrato = (
            await session.execute(
                select(Contrato.estado, Contrato.suscripcion_id).where(
                    Contrato.tenant_id == tenant_id,
                    Contrato.id == a.contrato_id,
                    Contrato.deleted_at.is_(None),
                )
            )
        ).one_or_none()
        nuevo, desde, a_contrato = a.canon_nuevo, a.fecha_efectiva, a.contrato_id
    estado, suscripcion_id = contrato if contrato is not None else (None, None)
    if estado != "vigente" or suscripcion_id is None:
        return await descartar(ajuste_id)
    await _programar(a_contrato, nuevo, desde)
    async with get_session() as session:
        a = await _bloquear(session, tenant_id, ajuste_id)
        if a.estado != "notificado":
            return _vista(a)
        c = (
            await session.execute(
                select(Contrato)
                .where(
                    Contrato.tenant_id == tenant_id,
                    Contrato.id == a.contrato_id,
                    Contrato.deleted_at.is_(None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        # El contrato pudo terminar o cambiar mientras se programaba el valor: no se toca el canon de otro contrato.
        if c is None or c.estado != "vigente" or c.canon != a.canon_anterior:
            a.estado = "descartado"
        else:
            c.canon = a.canon_nuevo
            a.estado = "aplicado"
            a.aplicado_at = datetime.now(UTC)
        await session.flush()
        return _vista(a)


async def aplicar_vencidos(hoy: date | None = None) -> int:
    tenant_id = _tenant()
    dia = hoy or _hoy()
    async with get_session() as session:
        ids = list(
            (
                await session.execute(
                    select(AjusteCanon.id).where(
                        AjusteCanon.tenant_id == tenant_id,
                        AjusteCanon.estado == "notificado",
                        AjusteCanon.fecha_efectiva <= dia,
                    )
                )
            ).scalars()
        )
    aplicados = 0
    for ajuste_id in ids:
        try:
            if (await aplicar(ajuste_id, dia)).estado == "aplicado":
                aplicados += 1
        except AjusteError as exc:
            log.warning("inmobiliario_ajuste_sin_aplicar", ajuste_id=str(ajuste_id), codigo=exc.codigo)
        except Exception as exc:
            log.error("inmobiliario_ajuste_aplicar_fallo", ajuste_id=str(ajuste_id), error=type(exc).__name__)
    return aplicados


# ---------------------------------------------------------------------------------------------------- cron
@dataclass
class Resumen:
    propuestos: int = 0
    aprobados: int = 0
    notificados: int = 0
    aplicados: int = 0


async def procesar(hoy: date | None = None) -> Resumen:
    """Los cuatro pasos para el negocio actual."""
    resumen = Resumen()
    resumen.propuestos = await proponer(hoy)
    resumen.aprobados = await aprobar_automaticos()
    resumen.notificados = await notificar_aprobados(hoy)
    await programar_notificados()
    resumen.aplicados = await aplicar_vencidos(hoy)
    return resumen


async def procesar_todos() -> Resumen:
    """El cron diario: recorre los negocios con el pack. Uno que falla no corta a los demás."""
    from pack_inmobiliario.cercanias import _negocios_activos
    from pack_inmobiliario.relevo import _pack_habilitado

    total = Resumen()
    for tenant_id in await _negocios_activos():
        try:
            async with tenant_scope(tenant_id):
                if not await _pack_habilitado(tenant_id):
                    continue  # el negocio deshabilitó el pack: su aviso se descartaría y el canon subiría sin aviso escrito
                parcial = await procesar()
        except Exception as exc:
            log.error("inmobiliario_ajustes_fallo", tenant_id=str(tenant_id), error=type(exc).__name__)
            continue
        total.propuestos += parcial.propuestos
        total.aprobados += parcial.aprobados
        total.notificados += parcial.notificados
        total.aplicados += parcial.aplicados
    return total


# ---------------------------------------------------------------------------------------------------- lectura
async def listar(
    *, contrato_id: uuid.UUID | None = None, estado: str | None = None, limite: int = 50, desplazamiento: int = 0
) -> tuple[list[AjusteVista], int]:
    tenant_id = _tenant()
    filtros = [AjusteCanon.tenant_id == tenant_id]
    if contrato_id is not None:
        filtros.append(AjusteCanon.contrato_id == contrato_id)
    if estado is not None:
        filtros.append(AjusteCanon.estado == estado)
    async with get_session() as session:
        total = (await session.execute(select(func.count()).select_from(AjusteCanon).where(*filtros))).scalar_one()
        filas = (
            await session.execute(
                select(AjusteCanon)
                .where(*filtros)
                .order_by(AjusteCanon.fecha_efectiva.desc(), AjusteCanon.id)
                .limit(limite)
                .offset(desplazamiento)
            )
        ).scalars()
        return [_vista(a) for a in filas], int(total)
