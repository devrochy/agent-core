"""Liberación de los referidos: los dos abonos, los topes y la recalificación (HU-REF-08, SPEC-55, ADR-0214 §6).

Tres entradas, una por cron (`core/tasks/referrals_release.py`), sobre `referral_trabajo_pendiente` (función definer
de 0164: solo ids, tenant y motivo; el contenido se lee después bajo el `tenant_scope` de su dueño):

- `liberar`: `espera_vencida`. Transacción A (referidor) y, a continuación, B y C (regalo del referido).
- `regalo_referido`: `regalo_pendiente`. Repite B y C de un referido ya `otorgado` cuyo regalo no se entregó.
- `recalificar`: `atribuido_con_pago` (un pago que califica y un evento perdido o llegado antes del commit del
  nacimiento) y `atribuido_sin_pago` (pasó `vigencia_pago_dias` sin pago de plan: `anulado`).

**En serie.** Las tres corren bajo `pg_try_advisory_xact_lock('referidos:programa')` en una conexión dedicada con una
transacción viva durante toda la corrida (no `get_session`: el candado de sesión se quedaría en una conexión del pool).
Si otra corrida lo tiene, esta se omite. Con eso el tope del programa no lo pasan dos referidores a la vez.

**Dinero.** El abono es inmutable y no hay abonos negativos: lo que se abona no se corrige.

- Transacción A, bajo el scope del referidor y en este orden: suscripción (`_suscripcion_bloqueada`) →
  `pg_advisory_xact_lock('billing:creditos:<tenant>')` → la fila (`FOR UPDATE`). El abono (`acreditar_bonificacion_unica`,
  origen `referral:<id>:referidor`, buscado en CUALQUIER ciclo) y el paso condicional `en_espera → otorgado` son la
  misma transacción. Si el `UPDATE` pasa y el abono no entra (`ya_acreditada`: el abono ya existía con la fila en
  espera), se deshace todo y se alerta como crítico.
- Transacción B, bajo el scope del referido: mismo orden de candados y mismo adaptador con
  `referral:<id>:referido`. La fila `referrals` es del referidor y la RLS la oculta aquí; la defensa contra el doble
  abono es la búsqueda por `origen` dentro del candado (`credit_grants` es solo de inserción).
- Transacción C, bajo el scope del referidor: `regalo_referido_estado` `pendiente → entregado | omitido`, con `UPDATE`
  condicional. Si B salió y C falla, el cron `regalo_referido` repite B (`ya_acreditada`) y C.

Nunca se sostienen candados de dos negocios a la vez: cada transacción abre un solo scope y termina antes de la
siguiente. El regalo del referido depende del referidor: un referido `anulado` no recibe B.

**Esperar no es rechazar.** Referidor suspendido o sin ciclo, y los topes, dejan la fila `en_espera` con
`ultimo_motivo_espera` y `intentos_liberacion`; se reintenta a diario. Solo el referidor sin ciclo (o suspendido) pasa
a `anulado` (`referidor_sin_ciclo`) a los `espera_sin_ciclo_max_dias` contados desde `libera_en`.

**`ahora` inyectable.** Los congelados (`libera_en`, `calificado_en`) no se pueden reescribir, así que las pruebas
«vencen» una espera pasando `ahora` (mismo patrón que `cerrar_ciclos_de_credito`).

Sin PII en logs: ids, estado y código del motivo; nunca nombres, correos ni teléfonos.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from core.billing.bonificacion import acreditar_bonificacion_unica
from core.db.models import AuditLog, Referral, SubscriptionPayment, Tenant
from core.db.session import get_engine, get_session
from core.notifications.catalog import referido_otorgado, regalo_de_bienvenida
from core.notifications.service import notify
from core.observability import metricas_negocio as metricas
from core.referrals import programa
from core.referrals.anulacion import (
    ANULA_PAGO_REVERTIDO,
    ANULA_REFERIDOR_SIN_CICLO,
    anular_en_sesion,
)
from core.referrals.consumidores import _vendedor_del_programa, evaluar_calificacion
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope

log = get_logger(__name__)

ACTOR = "referidos"
CANDADO_DEL_PROGRAMA = "referidos:programa"

# Motivos de `referral_trabajo_pendiente` (0164).
ESPERA_VENCIDA = "espera_vencida"
REGALO_PENDIENTE = "regalo_pendiente"
ATRIBUIDO_CON_PAGO = "atribuido_con_pago"
ATRIBUIDO_SIN_PAGO = "atribuido_sin_pago"

# Por qué una fila sigue `en_espera` (`ultimo_motivo_espera`) o por qué se anula (`motivo_codigo`).
ESPERA_SIN_CICLO = "sin_ciclo"
ESPERA_REFERIDOR_SUSPENDIDO = "referidor_suspendido"
ESPERA_TOPE_MENSUAL = "tope_mensual"
ESPERA_TOPE_PROGRAMA = "tope_programa"
_ESPERAS_QUE_VENCEN = (ESPERA_SIN_CICLO, ESPERA_REFERIDOR_SUSPENDIDO)
ANULA_REFERIDO_SUSPENDIDO = "referido_suspendido"
ANULA_REFERIDO_ELIMINADO = "referido_eliminado"
ANULA_PAGO_NO_VIGENTE = "pago_no_vigente"
ANULA_SIN_PAGO = "sin_pago_en_vigencia"

# Los reintentos de una espera son a diario: la corrida es horaria y no tiene sentido contar 24 intentos por día.
_REINTENTO_DIARIO = timedelta(hours=23)


class _AbonoInconsistente(Exception):
    """El paso a `otorgado` y el abono no coinciden: se deshace la transacción A completa."""

    def __init__(self, resultado: str) -> None:
        super().__init__(resultado)
        self.resultado = resultado


@dataclass(frozen=True)
class _Trabajo:
    id: uuid.UUID
    tenant_id: uuid.UUID
    motivo: str


# ------------------------------------------------------------------ en serie y lecturas
@asynccontextmanager
async def _en_serie() -> AsyncIterator[bool]:
    """`True` si esta corrida tiene el candado del programa durante todo el bloque; `False` si otra lo tiene."""
    async with get_engine().connect() as conexion:
        async with conexion.begin():
            obtenido = (
                await conexion.execute(
                    text("select pg_try_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": CANDADO_DEL_PROGRAMA}
                )
            ).scalar_one()
            yield bool(obtenido)


async def _trabajo(ahora: datetime, config: dict[str, Any], motivos: frozenset[str]) -> list[_Trabajo]:
    """Una sola página, sin repetir: lo que queda esperando (tope, sin ciclo) vuelve a salir en la función y un bucle
    hasta vaciarla no terminaría. La corrida siguiente toma otra pasada."""
    antes_de = ahora - timedelta(days=int(config["vigencia_pago_dias"]))
    async with get_session() as session:
        filas = (
            await session.execute(
                text("select id, tenant_id, motivo from referral_trabajo_pendiente(:ahora, :antes, :limite)"),
                {"ahora": ahora, "antes": antes_de, "limite": 500},
            )
        ).all()
    return [_Trabajo(f.id, f.tenant_id, f.motivo) for f in filas if f.motivo in motivos]


async def _estado_del_negocio(tenant_id: uuid.UUID) -> str:
    """`activo | suspendido | eliminado`. `tenants` es tabla de sistema: se lee sin depender de la RLS."""
    async with get_session() as session:
        tenant = await session.get(Tenant, tenant_id)
    if tenant is None or tenant.deleted_at is not None:
        return "eliminado"
    return "activo" if tenant.status == "active" else "suspendido"


async def _fila(referidor: uuid.UUID, referral_id: uuid.UUID) -> Referral | None:
    async with tenant_scope(referidor):
        async with get_session() as session:
            return (
                await session.execute(select(Referral).where(Referral.tenant_id == referidor, Referral.id == referral_id))
            ).scalar_one_or_none()


async def _fila_bloqueada(session: AsyncSession, referidor: uuid.UUID, referral_id: uuid.UUID) -> Referral | None:
    return (
        await session.execute(
            select(Referral).where(Referral.tenant_id == referidor, Referral.id == referral_id).with_for_update()
        )
    ).scalar_one_or_none()


async def _candado_de_creditos(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    """El de `creditos.py` y `feedback/revision.py` (ADR-0213 §7): quien abona y quien mide el saldo se serializan."""
    await session.execute(
        text("select pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"billing:creditos:{tenant_id}"}
    )


def _auditar(session: AsyncSession, tenant_id: uuid.UUID, accion: str, entrada: dict[str, Any], salida: dict[str, Any]) -> None:
    session.add(AuditLog(tenant_id=tenant_id, actor=ACTOR, action=accion, input=entrada, output=salida))


def _inicio_de_mes(ahora: datetime) -> datetime:
    return datetime(ahora.year, ahora.month, 1, tzinfo=UTC)


def _reciente(fila: Referral, ahora: datetime) -> bool:
    """Una espera ya intentada hace menos de un día no se vuelve a intentar todavía."""
    return fila.ultimo_motivo_espera is not None and fila.updated_at > ahora - _REINTENTO_DIARIO


# ------------------------------------------------------------------ anulaciones
async def _anular_fila(referidor: uuid.UUID, referral_id: uuid.UUID, motivo: str, ahora: datetime, *, desde: str) -> str:
    """Solo toma la fila (ADR-0214 §6): nunca la suscripción ni el candado del saldo."""
    async with tenant_scope(referidor):
        async with get_session() as session:
            fila = await _fila_bloqueada(session, referidor, referral_id)
            if fila is None or fila.estado != desde:
                return "ya_resuelto"
            await anular_en_sesion(session, fila, motivo, ahora, desde=desde)
    return "anulado"


# ------------------------------------------------------------------ liberación (transacción A)
async def _precomprobar_referido(fila: Referral) -> str | None:
    """Solo lectura, bajo el scope del referido: el motivo de anulación o `None` si todo sigue en pie. Una cancelación
    con el período ya pagado NO anula: solo cuentan el negocio y el pago congelado, que no debe estar revertido
    (`revertido_en`, HU-REF-09: el evento de reversa puede haberse perdido o llegar tarde, y el pago es la fuente)."""
    estado = await _estado_del_negocio(fila.referido_tenant_id)
    if estado == "eliminado":
        return ANULA_REFERIDO_ELIMINADO
    if estado == "suspendido":
        return ANULA_REFERIDO_SUSPENDIDO
    async with tenant_scope(fila.referido_tenant_id):
        async with get_session() as session:
            pago = (
                await session.execute(
                    select(SubscriptionPayment.status, SubscriptionPayment.revertido_en).where(
                        SubscriptionPayment.tenant_id == fila.referido_tenant_id,
                        SubscriptionPayment.id == fila.pago_id,
                        SubscriptionPayment.deleted_at.is_(None),
                    )
                )
            ).first()
    if pago is not None and pago.revertido_en is not None:
        return ANULA_PAGO_REVERTIDO
    return None if pago is not None and pago.status == "aprobado" else ANULA_PAGO_NO_VIGENTE


async def _esperar(session: AsyncSession, fila: Referral, motivo: str, config: dict[str, Any], ahora: datetime) -> str:
    """La fila sigue `en_espera`. Sin ciclo o con el referidor suspendido, a los `espera_sin_ciclo_max_dias` (desde
    `libera_en`) pasa a `anulado`; un tope nunca anula."""
    assert fila.libera_en is not None
    if motivo in _ESPERAS_QUE_VENCEN and ahora - fila.libera_en >= timedelta(days=int(config["espera_sin_ciclo_max_dias"])):
        await anular_en_sesion(session, fila, ANULA_REFERIDOR_SIN_CICLO, ahora, desde="en_espera")
        return "anulado"
    await session.execute(
        update(Referral)
        .where(Referral.tenant_id == fila.tenant_id, Referral.id == fila.id, Referral.estado == "en_espera")
        .values(intentos_liberacion=Referral.intentos_liberacion + 1, ultimo_motivo_espera=motivo)
    )
    log.info("referral_en_espera", referral_id=str(fila.id), motivo=motivo, intentos=fila.intentos_liberacion + 1)
    return motivo


async def _tope(session: AsyncSession, fila: Referral, config: dict[str, Any], ahora: datetime) -> str | None:
    """Topes del mes calendario (UTC), contados desde `referrals` y no desde `credit_grants`: el cierre del ciclo
    arrastra cada bonificación con su mismo `origen` y se contaría dos veces. Suma la recompensa de ESTA fila."""
    assert fila.recompensa_referidor is not None and fila.recompensa_referido is not None
    inicio = _inicio_de_mes(ahora)
    otorgados, creditos = (
        await session.execute(
            select(func.count(), func.coalesce(func.sum(Referral.recompensa_referidor), 0)).where(
                Referral.tenant_id == fila.tenant_id, Referral.estado == "otorgado", Referral.otorgado_en >= inicio
            )
        )
    ).one()
    if int(otorgados) + 1 > int(config["tope_otorgados_mes_referidor"]):
        return ESPERA_TOPE_MENSUAL
    if int(creditos) + fila.recompensa_referidor > int(config["tope_creditos_mes_referidor"]):
        return ESPERA_TOPE_MENSUAL
    del_programa = (await session.execute(text("select referral_creditos_otorgados_mes(:d)"), {"d": inicio})).scalar_one()
    if int(del_programa) + fila.recompensa_referidor + fila.recompensa_referido > int(config["tope_creditos_mes_programa"]):
        return ESPERA_TOPE_PROGRAMA
    return None


async def _transaccion_a(referidor: uuid.UUID, referral_id: uuid.UUID, config: dict[str, Any], ahora: datetime) -> str:
    """Abono al referidor y `en_espera → otorgado`, todo o nada. Devuelve `otorgado`, `anulado`, `ya_resuelto` o el
    motivo por el que sigue en espera."""
    from core.billing.service import _suscripcion_bloqueada

    # Antes de bloquear la suscripción: esa función CREA una Free si no existe, y eso no se quiere sobre un negocio
    # suspendido o purgado.
    activo = await _estado_del_negocio(referidor) == "activo"
    async with tenant_scope(referidor):
        async with get_session() as session:
            sub = None
            if activo:
                sub = await _suscripcion_bloqueada(session, referidor, ahora)
                await _candado_de_creditos(session, referidor)
            fila = await _fila_bloqueada(session, referidor, referral_id)
            if fila is None or fila.estado != "en_espera":
                return "ya_resuelto"
            if not activo:
                return await _esperar(session, fila, ESPERA_REFERIDOR_SUSPENDIDO, config, ahora)
            if sub is None or sub.period_start is None:
                return await _esperar(session, fila, ESPERA_SIN_CICLO, config, ahora)
            if (tope := await _tope(session, fila, config, ahora)) is not None:
                return await _esperar(session, fila, tope, config, ahora)
            assert fila.recompensa_referidor is not None
            abono = await acreditar_bonificacion_unica(
                session, referidor, f"referral:{fila.id}:referidor", fila.recompensa_referidor, now=ahora
            )
            if abono == "sin_ciclo":
                return await _esperar(session, fila, ESPERA_SIN_CICLO, config, ahora)
            hecho = await session.execute(
                update(Referral)
                .where(Referral.tenant_id == referidor, Referral.id == fila.id, Referral.estado == "en_espera")
                .values(estado="otorgado", otorgado_en=ahora, regalo_referido_estado="pendiente")
            )
            if abono != "acreditada" or hecho.rowcount != 1:
                # El abono ya existía con la fila en espera, o el paso no se dio: se deshace lo que se hizo.
                raise _AbonoInconsistente(abono if abono != "acreditada" else "transicion_sin_efecto")
            await notify(session, referidor, referido_otorgado(fila.id, fila.recompensa_referidor))
            _auditar(
                session,
                referidor,
                "referido_otorgado",
                {"referral_id": str(fila.id), "origen": f"referral:{fila.id}:referidor"},
                {"estado": "otorgado", "creditos": fila.recompensa_referidor, "config_version": fila.config_version},
            )
    log.info("referral_otorgado", referral_id=str(referral_id), plan_id=fila.plan_id)
    metricas.referido_transicion("otorgado")
    metricas.referido_creditos("referidor", fila.plan_id, fila.recompensa_referidor)
    return "otorgado"


async def _alertar_inconsistencia(referidor: uuid.UUID, referral_id: uuid.UUID, resultado: str) -> None:
    from core.shared.alerts import send_alert_once

    log.error("referral_abono_inconsistente", referral_id=str(referral_id), tenant_id=str(referidor), resultado=resultado)
    # Una vez al día por fila: la transacción se deshizo y la fila no cambia, así que la corrida horaria la vuelve a ver.
    await send_alert_once(
        f"referral_abono_inconsistente:{referral_id}",
        "Referido con el abono inconsistente",
        f"Referido {referral_id} (negocio {referidor}): el paso a otorgado y el abono no coinciden "
        f"(`{resultado}`). Se deshizo la transacción: la fila sigue en espera. Revisar a mano.",
        severity="critical",
    )


# ------------------------------------------------------------------ regalo del referido (transacciones B y C)
async def _transaccion_b(fila: Referral, ahora: datetime, config: dict[str, Any]) -> str:
    """Abono al referido bajo SU scope. `entregado`, `omitido` (el negocio ya no está activo, o no tuvo ciclo en
    `espera_sin_ciclo_max_dias`) o `sin_ciclo` (sigue pendiente y se reintenta)."""
    from core.billing.service import _suscripcion_bloqueada

    referido = fila.referido_tenant_id
    if await _estado_del_negocio(referido) != "activo":
        return "omitido"
    assert fila.recompensa_referido is not None
    sin_ciclo = "sin_ciclo"
    if fila.otorgado_en is not None and ahora - fila.otorgado_en >= timedelta(days=int(config["espera_sin_ciclo_max_dias"])):
        sin_ciclo = "omitido"
    acreditada = False
    async with tenant_scope(referido):
        async with get_session() as session:
            sub = await _suscripcion_bloqueada(session, referido, ahora)
            await _candado_de_creditos(session, referido)
            if sub.period_start is None:
                return sin_ciclo
            abono = await acreditar_bonificacion_unica(
                session, referido, f"referral:{fila.id}:referido", fila.recompensa_referido, now=ahora
            )
            if abono == "sin_ciclo":
                return sin_ciclo
            if abono == "acreditada":
                acreditada = True
                await notify(session, referido, regalo_de_bienvenida(fila.id, fila.recompensa_referido))
                _auditar(
                    session,
                    referido,
                    "regalo_de_bienvenida",
                    {"origen": f"referral:{fila.id}:referido"},
                    {"creditos": fila.recompensa_referido},
                )
            # `ya_acreditada` es el camino normal de recuperación tras una caída entre B y C, no una alerta.
    if acreditada:  # tras el commit: un reintento que solo encuentra el abono hecho no cuenta dos veces
        metricas.referido_creditos("referido", fila.plan_id, fila.recompensa_referido)
    return "entregado"


async def _transaccion_c(referidor: uuid.UUID, referral_id: uuid.UUID, destino: str) -> bool:
    """`pendiente → entregado | omitido` bajo el scope del referidor, con `UPDATE` condicional."""
    async with tenant_scope(referidor):
        async with get_session() as session:
            hecho = await session.execute(
                update(Referral)
                .where(
                    Referral.tenant_id == referidor,
                    Referral.id == referral_id,
                    Referral.estado == "otorgado",
                    Referral.regalo_referido_estado == "pendiente",
                )
                .values(regalo_referido_estado=destino)
            )
            if hecho.rowcount == 1:
                _auditar(
                    session,
                    referidor,
                    "regalo_referido_entregado" if destino == "entregado" else "regalo_referido_omitido",
                    {"referral_id": str(referral_id)},
                    {"regalo_referido_estado": destino},
                )
    return hecho.rowcount == 1


async def _pago_revertido(fila: Referral) -> bool:
    """¿El pago congelado de la fila se revirtió? Bajo el scope del referido (el pago es suyo)."""
    async with tenant_scope(fila.referido_tenant_id):
        async with get_session() as session:
            revertido = (
                await session.execute(
                    select(SubscriptionPayment.revertido_en).where(
                        SubscriptionPayment.tenant_id == fila.referido_tenant_id, SubscriptionPayment.id == fila.pago_id
                    )
                )
            ).scalar_one_or_none()
    return revertido is not None


async def _regalo(referidor: uuid.UUID, referral_id: uuid.UUID, config: dict[str, Any], ahora: datetime) -> str:
    fila = await _fila(referidor, referral_id)
    if fila is None or fila.estado != "otorgado" or fila.regalo_referido_estado != "pendiente":
        return "ya_resuelto"
    if await _pago_revertido(fila):
        # Un pago revertido no regala nada al referido (HU-REF-09), aunque el evento de reversa se haya perdido.
        await _transaccion_c(referidor, referral_id, "omitido")
        log.warning("referral_regalo_omitido_por_reversa", referral_id=str(referral_id))
        return "omitido"
    resultado = await _transaccion_b(fila, ahora, config)
    if resultado == "sin_ciclo":
        log.info("referral_regalo_sin_ciclo", referral_id=str(referral_id))
        return "pendiente"
    await _transaccion_c(referidor, referral_id, resultado)
    log.info("referral_regalo", referral_id=str(referral_id), resultado=resultado)
    return resultado


# ------------------------------------------------------------------ cada fila
async def _liberar_una(item: _Trabajo, config: dict[str, Any], ahora: datetime, resumen: dict[str, int]) -> None:
    fila = await _fila(item.tenant_id, item.id)
    if fila is None or fila.estado != "en_espera" or fila.libera_en is None or fila.libera_en > ahora:
        return
    if _reciente(fila, ahora):
        resumen["reintento_pendiente"] = resumen.get("reintento_pendiente", 0) + 1
        return
    if (motivo := await _precomprobar_referido(fila)) is not None:
        resultado = await _anular_fila(item.tenant_id, item.id, motivo, ahora, desde="en_espera")
    else:
        try:
            resultado = await _transaccion_a(item.tenant_id, item.id, config, ahora)
        except _AbonoInconsistente as exc:
            await _alertar_inconsistencia(item.tenant_id, item.id, exc.resultado)
            resumen["inconsistentes"] = resumen.get("inconsistentes", 0) + 1
            return
    resumen[resultado] = resumen.get(resultado, 0) + 1
    if resultado == "otorgado":
        # Aparte y reintentable: una falla aquí no deshace el abono del referidor.
        try:
            regalo = f"regalo_{await _regalo(item.tenant_id, item.id, config, ahora)}"
            resumen[regalo] = resumen.get(regalo, 0) + 1
        except Exception as exc:
            resumen["regalo_fallido"] = resumen.get("regalo_fallido", 0) + 1
            log.error("referral_regalo_fallo", referral_id=str(item.id), error=type(exc).__name__)


# ------------------------------------------------------------------ entradas
async def _correr(job: str, motivos: frozenset[str], ahora: datetime | None) -> dict[str, int]:
    inicio = time.monotonic()
    resumen = await _correr_medido(motivos, ahora)
    # Las corridas que no hicieron nada (programa apagado, serie ocupada) también miden: su ausencia es la señal de que
    # el cron murió, y `referral_salud()` mide la edad real de la fila vencida.
    metricas.referido_cron(job, time.monotonic() - inicio, resumen.get("fallidos", 0))
    return resumen


async def _correr_medido(motivos: frozenset[str], ahora: datetime | None) -> dict[str, int]:
    ahora = ahora or datetime.now(UTC)
    vendedor = await _vendedor_del_programa()
    if vendedor is None:
        log.warning("referral_cron_sin_vendedor")
        return {"sin_vendedor": 1}
    config = await programa.leer(vendedor)
    if not config["activo"]:
        # Apagar congela todo sin perder estado: las filas siguen donde estaban (ADR-0214 §7).
        return {"programa_apagado": 1}
    resumen: dict[str, int] = {}
    async with _en_serie() as obtenido:
        if not obtenido:
            log.info("referral_cron_serie_ocupada")
            return {"serie_ocupada": 1}
        for item in await _trabajo(ahora, config, motivos):
            try:
                await _procesar(item, config, ahora, resumen)
            except DBAPIError as exc:
                resumen["fallidos"] = resumen.get("fallidos", 0) + 1
                log.error("referral_cron_fallo", referral_id=str(item.id), motivo=item.motivo, error=type(exc.orig).__name__)
            except Exception as exc:  # una fila no frena a las demás
                resumen["fallidos"] = resumen.get("fallidos", 0) + 1
                log.error("referral_cron_fallo", referral_id=str(item.id), motivo=item.motivo, error=type(exc).__name__)
    if resumen:
        log.info("referral_cron", motivos=sorted(motivos), **resumen)
    return resumen


async def _procesar(item: _Trabajo, config: dict[str, Any], ahora: datetime, resumen: dict[str, int]) -> None:
    if item.motivo == ESPERA_VENCIDA:
        await _liberar_una(item, config, ahora, resumen)
    elif item.motivo == REGALO_PENDIENTE:
        resultado = await _regalo(item.tenant_id, item.id, config, ahora)
        resumen[f"regalo_{resultado}"] = resumen.get(f"regalo_{resultado}", 0) + 1
    elif item.motivo == ATRIBUIDO_CON_PAGO:
        resultado = await evaluar_calificacion(item.id, item.tenant_id)
        if resultado == "sin_pago":
            # La función de 0164 cuenta cualquier pago de plan aprobado, no solo los de `proveedores_que_califican`: un
            # atribuido cuyo único pago no califica (p. ej. el manual del master) nunca saldría como `atribuido_sin_pago`.
            resultado = await _vencer_si_pasó_la_vigencia(item, config, ahora)
        resumen[resultado] = resumen.get(resultado, 0) + 1
    elif item.motivo == ATRIBUIDO_SIN_PAGO:
        resultado = await _anular_fila(item.tenant_id, item.id, ANULA_SIN_PAGO, ahora, desde="atribuido")
        resumen[resultado] = resumen.get(resultado, 0) + 1


async def _vencer_si_pasó_la_vigencia(item: _Trabajo, config: dict[str, Any], ahora: datetime) -> str:
    fila = await _fila(item.tenant_id, item.id)
    if fila is None or fila.estado != "atribuido":
        return "ya_resuelto"
    if fila.created_at > ahora - timedelta(days=int(config["vigencia_pago_dias"])):
        return "sin_pago"
    return await _anular_fila(item.tenant_id, item.id, ANULA_SIN_PAGO, ahora, desde="atribuido")


async def liberar(ahora: datetime | None = None) -> dict[str, int]:
    """Cron `core.referrals_liberar`: las esperas vencidas (y, a continuación de cada una, el regalo del referido)."""
    return await _correr("liberar", frozenset({ESPERA_VENCIDA}), ahora)


async def regalo_referido(ahora: datetime | None = None) -> dict[str, int]:
    """Cron `core.referrals_regalo`: reintenta el regalo de los `otorgado` que lo tienen `pendiente`."""
    return await _correr("regalo_referido", frozenset({REGALO_PENDIENTE}), ahora)


async def recalificar(ahora: datetime | None = None) -> dict[str, int]:
    """Cron `core.referrals_recalificar`: un pago que califica cuyo evento se perdió, y los `atribuido` sin pago que
    pasaron `vigencia_pago_dias`."""
    return await _correr("recalificar", frozenset({ATRIBUIDO_CON_PAGO, ATRIBUIDO_SIN_PAGO}), ahora)


__all__ = ["liberar", "recalificar", "regalo_referido"]
