"""Contrato de arriendo como registro y cobro del canon (ADR-0156 §8, ADR-0160, HU-INMO-23, SPEC-28).

El contrato es el registro del arriendo (inmueble, arrendatario, canon, día de pago, fechas). El COBRO no se duplica: al
marcarlo vigente se crea su suscripción de plazo fijo con `core.subscriptions.crear_contrato` (referencia `contrato:<id>`,
`autogestion=false`, pack dueño `pack_inmobiliario`) y `pack_subscriptions` hace lo suyo (cargos, link, recordatorios en
horario legal, mora). Este pack nunca importa ni lee las tablas de otro pack: el estado de los cargos llega por eventos y
queda en el espejo (`cobro.py`).

Reglas:
- `Contrato.estado` solo lo asignan las funciones de este módulo (`marcar_vigente`, `terminar`, `cerrar_vencidos`); lo vigila
  `tests/test_pack_inmobiliario_contratos_estatico.py` con AST (molde de ADR-0181).
- Un contrato vigente por inmueble: lo garantiza el único parcial de la migración 0008, no una lectura previa.
- `marcar_vigente` va en tres pasos porque la suscripción vive en otra transacción (otro pack): 1) el contrato pasa a
  `vigente` y se confirma (el único parcial es el candado); 2) se crea la suscripción, idempotente por su referencia; 3) se
  guarda `suscripcion_id`. Si el paso 2 falla, el contrato vuelve a `borrador`. Si el proceso muere entre el 1 y el 3, el
  contrato queda `vigente` sin suscripción (`estado_cobro = sin_suscripcion`) y volver a marcarlo reintenta el paso 2 sin
  duplicar nada.
- Todo lo que viene de fuera es dato (invariante 7): el negocio sale de `tenant_scope`, nunca del payload ni del modelo.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from core.db.models import Customer
from core.db.session import get_owned, get_session
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id, tenant_scope
from core.subscriptions import SubscriptionError, capability_del_negocio, crear_contrato
from pack_inmobiliario.models import (
    REGLAS_INCREMENTO,
    USOS_CONTRATO,
    Contrato,
    ContratoCargo,
    Inmueble,
)

log = get_logger(__name__)

PLUGIN_ID = "pack_inmobiliario"
PREFIJO_REFERENCIA = "contrato:"
OPERACIONES_ARRENDABLES = ("arriendo", "venta_arriendo")


class ContratoError(Exception):
    """Rechazo de negocio con un `codigo` estable (la API lo traduce a HTTP)."""

    def __init__(self, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.codigo = codigo


@dataclass(frozen=True)
class ContratoVista:
    """Foto inmutable de un contrato (el ORM no sobrevive a la sesión)."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    inmueble_id: uuid.UUID
    arrendatario_customer_id: uuid.UUID
    canon: Decimal
    moneda: str
    dia_pago: int
    fecha_inicio: date
    fecha_fin: date | None
    estado: str
    estado_cobro: str
    uso: str
    regla_incremento: str
    puntos_adicionales: Decimal
    en_mora_desde: datetime | None
    suscripcion_id: uuid.UUID | None
    referencia: str | None
    vigente_at: datetime | None
    terminado_at: datetime | None
    created_at: datetime


def _vista(c: Contrato) -> ContratoVista:
    return ContratoVista(
        id=c.id,
        tenant_id=c.tenant_id,
        inmueble_id=c.inmueble_id,
        arrendatario_customer_id=c.arrendatario_customer_id,
        canon=c.canon,
        moneda=c.moneda,
        dia_pago=c.dia_pago,
        fecha_inicio=c.fecha_inicio,
        fecha_fin=c.fecha_fin,
        estado=c.estado,
        estado_cobro=c.estado_cobro,
        uso=c.uso,
        regla_incremento=c.regla_incremento,
        puntos_adicionales=c.puntos_adicionales,
        en_mora_desde=c.en_mora_desde,
        suscripcion_id=c.suscripcion_id,
        referencia=c.referencia,
        vigente_at=c.vigente_at,
        terminado_at=c.terminado_at,
        created_at=c.created_at,
    )


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


def referencia_de(contrato_id: uuid.UUID) -> str:
    return f"{PREFIJO_REFERENCIA}{contrato_id}"


# ---------------------------------------------------------------------------------------------------- validación
def _canon(valor: Any) -> Decimal:
    try:
        canon = Decimal(str(valor))
    except (InvalidOperation, ValueError):
        raise ContratoError("canon_invalido", "El canon no es válido.") from None
    if not canon.is_finite() or canon <= 0:
        raise ContratoError("canon_invalido", "El canon debe ser mayor que cero.")
    return canon.quantize(Decimal("0.01"))


def _validar_fechas(dia_pago: Any, inicio: date, fin: date | None) -> int:
    if isinstance(dia_pago, bool) or not isinstance(dia_pago, int) or not 1 <= dia_pago <= 31:
        raise ContratoError("dia_pago_invalido", "El día de pago debe estar entre 1 y 31.")
    if fin is not None and fin < inicio:
        raise ContratoError("fechas_invalidas", "El fin del contrato es anterior a su inicio.")
    return dia_pago


def _incremento(uso: Any, regla: Any, puntos: Any) -> tuple[str, str, Decimal]:
    """Uso y regla de incremento pactada. `puntos` son puntos sobre el IPC (`ipc_mas_puntos`) o el porcentaje fijo (`fijo_pct`)."""
    if uso not in USOS_CONTRATO:
        raise ContratoError("uso_invalido", f"El uso debe ser uno de {list(USOS_CONTRATO)}.")
    if regla not in REGLAS_INCREMENTO:
        raise ContratoError(
            "regla_incremento_invalida", f"La regla de incremento debe ser una de {list(REGLAS_INCREMENTO)}."
        )
    try:
        valor = Decimal(str(puntos))
    except (InvalidOperation, ValueError):
        raise ContratoError("puntos_invalidos", "Los puntos del incremento no son válidos.") from None
    if not valor.is_finite() or not Decimal(0) <= valor <= Decimal(100):
        raise ContratoError("puntos_invalidos", "Los puntos del incremento deben estar entre 0 y 100.")
    if regla == "fijo_pct" and valor <= 0:
        raise ContratoError("puntos_invalidos", "El porcentaje fijo debe ser mayor que cero.")
    return str(uso), str(regla), valor.quantize(Decimal("0.01"))


async def _arrendable(session: Any, tenant_id: uuid.UUID, inmueble_id: uuid.UUID) -> Inmueble:
    inmueble = await get_owned(session, Inmueble, inmueble_id, tenant_id)
    if inmueble is None or inmueble.deleted_at is not None:
        raise ContratoError("inmueble_inexistente", "El inmueble no existe en este negocio.")
    if inmueble.operacion not in OPERACIONES_ARRENDABLES:
        raise ContratoError("inmueble_no_arrendable", "El inmueble no se ofrece en arriendo.")
    return inmueble


async def _cliente_del_negocio(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> None:
    cliente = await get_owned(session, Customer, customer_id, tenant_id)
    if cliente is None or cliente.deleted_at is not None:
        raise ContratoError("cliente_inexistente", "El arrendatario no existe en este negocio.")


async def _vivo(
    session: Any, tenant_id: uuid.UUID, contrato_id: uuid.UUID, *, bloquear: bool = False
) -> Contrato:
    consulta = select(Contrato).where(
        Contrato.tenant_id == tenant_id, Contrato.id == contrato_id, Contrato.deleted_at.is_(None)
    )
    contrato = (
        await session.execute(consulta.with_for_update() if bloquear else consulta)
    ).scalar_one_or_none()
    if contrato is None:
        raise ContratoError("contrato_inexistente", "El contrato no existe en este negocio.")
    return contrato


# ---------------------------------------------------------------------------------------------------- registro
async def crear_borrador(
    *,
    inmueble_id: uuid.UUID,
    arrendatario_customer_id: uuid.UUID,
    canon: Any,
    dia_pago: int,
    fecha_inicio: date,
    fecha_fin: date | None = None,
    moneda: str = "COP",
    uso: str = "vivienda",
    regla_incremento: str = "ipc",
    puntos_adicionales: Any = 0,
    creado_por: uuid.UUID | None = None,
) -> ContratoVista:
    """Registra el contrato en `borrador`: todavía no cobra nada."""
    tenant_id = _tenant()
    valor = _canon(canon)
    uso_, regla, puntos = _incremento(uso, regla_incremento, puntos_adicionales)
    dia = _validar_fechas(dia_pago, fecha_inicio, fecha_fin)
    divisa = str(moneda or "").strip().upper()
    if len(divisa) != 3 or not divisa.isalpha():
        raise ContratoError("moneda_invalida", "La moneda no es válida.")
    async with get_session() as session:
        await _arrendable(session, tenant_id, inmueble_id)
        await _cliente_del_negocio(session, tenant_id, arrendatario_customer_id)
        contrato = Contrato(
            tenant_id=tenant_id,
            inmueble_id=inmueble_id,
            arrendatario_customer_id=arrendatario_customer_id,
            canon=valor,
            moneda=divisa,
            dia_pago=dia,
            fecha_inicio=fecha_inicio,
            fecha_fin=fecha_fin,
            uso=uso_,
            regla_incremento=regla,
            puntos_adicionales=puntos,
            creado_por=creado_por,
        )
        session.add(contrato)
        await session.flush()
        return _vista(contrato)


async def editar_borrador(contrato_id: uuid.UUID, cambios: dict[str, Any]) -> ContratoVista:
    """Solo un borrador se edita: el vigente ya cobra y sus condiciones no se reescriben a mano (el cambio de canon es el
    incremento anual, HU-INMO-24 `ajustes.py`)."""
    tenant_id = _tenant()
    permitidos = {
        "canon",
        "dia_pago",
        "fecha_inicio",
        "fecha_fin",
        "moneda",
        "arrendatario_customer_id",
        "uso",
        "regla_incremento",
        "puntos_adicionales",
    }
    sobrantes = set(cambios) - permitidos
    if sobrantes:
        raise ContratoError("campo_invalido", f"Campos que no se editan: {sorted(sobrantes)}.")
    async with get_session() as session:
        c = await _vivo(session, tenant_id, contrato_id, bloquear=True)
        if c.estado != "borrador":
            raise ContratoError("contrato_no_editable", "Solo un contrato en borrador se edita.")
        if "canon" in cambios:
            c.canon = _canon(cambios["canon"])
        if "arrendatario_customer_id" in cambios:
            await _cliente_del_negocio(session, tenant_id, cambios["arrendatario_customer_id"])
            c.arrendatario_customer_id = cambios["arrendatario_customer_id"]
        if "moneda" in cambios:
            divisa = str(cambios["moneda"] or "").strip().upper()
            if len(divisa) != 3 or not divisa.isalpha():
                raise ContratoError("moneda_invalida", "La moneda no es válida.")
            c.moneda = divisa
        if {"uso", "regla_incremento", "puntos_adicionales"} & set(cambios):
            c.uso, c.regla_incremento, c.puntos_adicionales = _incremento(
                cambios.get("uso", c.uso),
                cambios.get("regla_incremento", c.regla_incremento),
                cambios.get("puntos_adicionales", c.puntos_adicionales),
            )
        inicio = cambios.get("fecha_inicio", c.fecha_inicio)
        fin = cambios["fecha_fin"] if "fecha_fin" in cambios else c.fecha_fin
        c.dia_pago = _validar_fechas(cambios.get("dia_pago", c.dia_pago), inicio, fin)
        c.fecha_inicio, c.fecha_fin = inicio, fin
        await session.flush()
        return _vista(c)


# ---------------------------------------------------------------------------------------------------- vigente
async def _reclamar_vigente(contrato_id: uuid.UUID) -> tuple[ContratoVista, bool]:
    """Paso 1: el contrato pasa a `vigente` y se confirma. El único parcial es el candado de «uno por inmueble».

    Devuelve la foto y si YA estaba vigente (reintento de un marcado que quedó a medias)."""
    tenant_id = _tenant()
    async with get_session() as session:
        c = await _vivo(session, tenant_id, contrato_id, bloquear=True)
        if c.estado == "vigente":
            return _vista(c), True
        if c.estado != "borrador":
            raise ContratoError(
                "contrato_no_vigenciable", "Solo un contrato en borrador se marca vigente."
            )
        await _arrendable(session, tenant_id, c.inmueble_id)
        await _cliente_del_negocio(session, tenant_id, c.arrendatario_customer_id)
        c.estado = "vigente"
        c.vigente_at = datetime.now(UTC)
        c.referencia = referencia_de(c.id)
        try:
            await session.flush()
        except IntegrityError as exc:
            if "uq_pack_inmobiliario_contratos_vigente" in str(exc.orig):
                raise ContratoError(
                    "inmueble_con_contrato_vigente",
                    "El inmueble ya tiene un contrato de arriendo vigente.",
                ) from exc
            raise
        return _vista(c), False


async def _devolver_a_borrador(contrato_id: uuid.UUID) -> None:
    """Compensación del paso 2: sin suscripción no hay contrato vigente."""
    tenant_id = _tenant()
    async with get_session() as session:
        c = await _vivo(session, tenant_id, contrato_id, bloquear=True)
        if c.estado == "vigente" and c.suscripcion_id is None:
            c.estado = "borrador"
            c.vigente_at = None
            c.referencia = None


# Rechazos del proveedor que NO dejan nada creado y dependen solo de los datos del contrato: el contrato vuelve a borrador
# para corregirlos. Cualquier otro fallo (carrera, red, `contrato_distinto`) deja el contrato vigente SIN cobro y reintentable:
# volver a borrador después de que la suscripción sí se creó ataría la referencia a datos que luego se editarían.
_RECHAZOS_DETERMINISTAS = ("cobro_contrato_invalido", "cobro_no_disponible")


async def _proveedor_de_cobro(tenant_id: uuid.UUID) -> Any:
    try:
        capacidad = await capability_del_negocio(tenant_id)
    except SubscriptionError as exc:
        raise ContratoError(f"cobro_{exc.code}", exc.message) from exc
    if capacidad is None or not callable(getattr(capacidad, "crear_contrato", None)):
        raise ContratoError(
            "cobro_no_disponible",
            "El negocio no tiene un proveedor de suscripciones que cobre contratos.",
        )
    return capacidad


async def marcar_vigente(contrato_id: uuid.UUID) -> ContratoVista:
    """Marca el contrato vigente y crea su cobro (suscripción de plazo fijo). Idempotente: volver a llamarlo sobre un contrato
    que quedó vigente sin suscripción reintenta la creación; sobre uno completo no hace nada."""
    tenant_id = _tenant()
    capacidad = await _proveedor_de_cobro(
        tenant_id
    )  # antes de tocar el estado: sin proveedor no hay nada que deshacer
    vista, ya_vigente = await _reclamar_vigente(contrato_id)
    if vista.suscripcion_id is not None:
        return vista
    try:
        suscripcion_id = await _crear_suscripcion(capacidad, vista)
    except ContratoError as exc:
        if not ya_vigente and exc.codigo in _RECHAZOS_DETERMINISTAS:
            await _devolver_a_borrador(contrato_id)
        raise
    async with get_session() as session:
        c = await _vivo(session, tenant_id, contrato_id, bloquear=True)
        c.suscripcion_id = suscripcion_id
        if c.estado_cobro == "sin_suscripcion":
            c.estado_cobro = "al_dia"  # nada que cobrar todavía: el primer cargo lo genera el cron de suscripciones
        await session.flush()
        return _vista(c)


async def _crear_suscripcion(capacidad: Any, c: ContratoVista) -> uuid.UUID:
    async with get_session() as session:
        codigo = (
            await session.execute(
                select(Inmueble.codigo).where(
                    Inmueble.tenant_id == c.tenant_id, Inmueble.id == c.inmueble_id
                )
            )
        ).scalar_one_or_none()
    try:
        vista = await crear_contrato(
            capacidad,
            customer_id=c.arrendatario_customer_id,
            referencia=c.referencia or referencia_de(c.id),
            # El concepto lo ven las tools `sub_*` al pedir cuál contrato: sale del servidor y no lleva la dirección (D-SPEC-28-8).
            concepto=f"Canon {codigo}" if codigo else "Canon de arriendo",
            valor=c.canon,
            inicio=c.fecha_inicio,
            dia_pago=c.dia_pago,
            fin=c.fecha_fin,
            moneda=c.moneda,
            periodicidad="mensual",
            cobrar_periodo_inicial=False,
            autogestion=False,
            pack_duenio=PLUGIN_ID,
        )
    except SubscriptionError as exc:
        raise ContratoError(f"cobro_{exc.code}", exc.message) from exc
    if vista is None:
        raise ContratoError(
            "cobro_no_disponible", "El proveedor de suscripciones no cobra contratos de plazo fijo."
        )
    return uuid.UUID(str(vista.get("subscription_id")))


# ---------------------------------------------------------------------------------------------------- fin
async def terminar(contrato_id: uuid.UUID, *, actor: str) -> ContratoVista:
    """Termina el contrato: cancela su suscripción (los cargos ya generados siguen su curso) y lo deja `terminado`.

    `actor` es `admin:<id>`: la gestión de una suscripción sin autogestión es del panel o del pack dueño (ADR-0160 §3)."""
    tenant_id = _tenant()
    async with get_session() as session:
        c = await _vivo(session, tenant_id, contrato_id)
        if c.estado != "vigente":
            raise ContratoError("contrato_no_vigente", "Solo un contrato vigente se termina.")
        suscripcion_id = c.suscripcion_id
    if suscripcion_id is not None:
        capacidad = await _proveedor_de_cobro(tenant_id)
        try:
            await capacidad.cancel(suscripcion_id, reason="contrato_terminado", actor=actor)
        except SubscriptionError as exc:
            # Ya cancelada (por fin de plazo) no es un error: el contrato igual termina.
            if exc.code != "suscripcion_no_encontrada":
                raise ContratoError(f"cobro_{exc.code}", exc.message) from exc
    return await _cerrar(contrato_id)


async def _cerrar(contrato_id: uuid.UUID) -> ContratoVista:
    tenant_id = _tenant()
    async with get_session() as session:
        c = await _vivo(session, tenant_id, contrato_id, bloquear=True)
        if c.estado == "vigente":
            c.estado = "terminado"
            c.terminado_at = datetime.now(UTC)
            await session.flush()
        return _vista(c)


async def cerrar_vencidos(hoy: date | None = None) -> int:
    """Pasa a `terminado` los contratos vigentes cuyo fin ya pasó y cuya suscripción ya terminó (`fin_de_plazo`).

    Pregunta al contrato público de suscripciones (`get`), no a sus tablas. Un contrato con cargos por cobrar sigue vigente
    hasta que la suscripción se cancele. Negocio actual."""
    tenant_id = _tenant()
    limite = hoy or datetime.now(UTC).date()
    async with get_session() as session:
        candidatos = list(
            (
                await session.execute(
                    select(Contrato.id, Contrato.suscripcion_id).where(
                        Contrato.tenant_id == tenant_id,
                        Contrato.estado == "vigente",
                        Contrato.deleted_at.is_(None),
                        Contrato.fecha_fin.is_not(None),
                        Contrato.fecha_fin < limite,
                        Contrato.suscripcion_id.is_not(None),
                    )
                )
            ).all()
        )
    if not candidatos:
        return 0
    capacidad = await capability_del_negocio(tenant_id)
    if capacidad is None:
        return 0
    cerrados = 0
    for contrato_id, suscripcion_id in candidatos:
        try:
            await capacidad.get(suscripcion_id)
        except SubscriptionError as exc:
            # `get` no ve las canceladas (`suscripcion_no_encontrada`): el fin de plazo la canceló y el contrato termina.
            if exc.code == "suscripcion_no_encontrada":
                await _cerrar(contrato_id)
                cerrados += 1
    return cerrados


async def cerrar_vencidos_todos() -> int:
    """El cron diario: recorre los negocios con contratos vigentes que ya vencieron. Uno que falla no corta a los demás."""
    from pack_inmobiliario.cercanias import _negocios_activos

    negocios = await _negocios_activos()
    total = 0
    for tenant_id in negocios:
        try:
            async with tenant_scope(tenant_id):
                total += await cerrar_vencidos()
        except Exception as exc:
            log.error(
                "inmobiliario_contratos_cierre_fallo",
                tenant_id=str(tenant_id),
                error=type(exc).__name__,
            )
    return total


# ---------------------------------------------------------------------------------------------------- lectura
async def obtener(contrato_id: uuid.UUID) -> ContratoVista:
    tenant_id = _tenant()
    async with get_session() as session:
        return _vista(await _vivo(session, tenant_id, contrato_id))


async def listar(
    *,
    estado: str | None = None,
    estado_cobro: str | None = None,
    inmueble_id: uuid.UUID | None = None,
    arrendatario_customer_id: uuid.UUID | None = None,
    limite: int = 50,
    desplazamiento: int = 0,
) -> tuple[list[ContratoVista], int]:
    tenant_id = _tenant()
    filtros = [Contrato.tenant_id == tenant_id, Contrato.deleted_at.is_(None)]
    if estado is not None:
        filtros.append(Contrato.estado == estado)
    if estado_cobro is not None:
        filtros.append(Contrato.estado_cobro == estado_cobro)
    if inmueble_id is not None:
        filtros.append(Contrato.inmueble_id == inmueble_id)
    if arrendatario_customer_id is not None:
        filtros.append(Contrato.arrendatario_customer_id == arrendatario_customer_id)
    async with get_session() as session:
        total = (
            await session.execute(select(func.count()).select_from(Contrato).where(*filtros))
        ).scalar_one()
        filas = (
            await session.execute(
                select(Contrato)
                .where(*filtros)
                .order_by(Contrato.created_at.desc(), Contrato.id)
                .limit(limite)
                .offset(desplazamiento)
            )
        ).scalars()
        return [_vista(c) for c in filas], int(total)


async def cargos_de(contrato_id: uuid.UUID) -> list[ContratoCargo]:
    """El espejo de cargos del contrato (más reciente primero)."""
    tenant_id = _tenant()
    async with get_session() as session:
        await _vivo(session, tenant_id, contrato_id)
        filas = (
            await session.execute(
                select(ContratoCargo)
                .where(
                    ContratoCargo.tenant_id == tenant_id, ContratoCargo.contrato_id == contrato_id
                )
                .order_by(ContratoCargo.periodo.desc())
            )
        ).scalars()
        return list(filas)


async def vigentes_del_cliente(customer_id: uuid.UUID) -> list[tuple[ContratoVista, str | None]]:
    """Contratos vigentes con cobro de ESTE arrendatario en el negocio actual, con el código de su inmueble. Es lo único que
    ve `inmo_link_canon`: el cliente sale del servidor (ToolContext), nunca de un argumento del modelo."""
    tenant_id = _tenant()
    async with get_session() as session:
        filas = (
            await session.execute(
                select(Contrato, Inmueble.codigo)
                .join(
                    Inmueble,
                    (Inmueble.tenant_id == Contrato.tenant_id)
                    & (Inmueble.id == Contrato.inmueble_id),
                )
                .where(
                    Contrato.tenant_id == tenant_id,
                    Contrato.arrendatario_customer_id == customer_id,
                    Contrato.estado == "vigente",
                    Contrato.suscripcion_id.is_not(None),
                    Contrato.deleted_at.is_(None),
                )
                .order_by(Contrato.created_at, Contrato.id)
            )
        ).all()
        return [(_vista(c), codigo) for c, codigo in filas]
