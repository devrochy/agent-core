"""API admin del pack de Cobranza (ADR-0079).

Montada en `/api/v1/pack/cobranza`. Cubre lo más usado del panel: resumen,
reglas de negociación, carteras, cobros (pagos), promesas, gestores y las
secciones operativas (monitoreo, alertas de acceso y auditoría). El resto
(carteras a fondo, dispositivos, reportes, propietario, caja/liquidaciones)
sigue en el panel clásico enlazado.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select

from core.access import devices as accesos
from core.access.devices import AccesoError
from core.access.events import sufijo
from core.admin.auth import hash_password
from core.admin.permissions import _filas_explicitas, effective_access
from core.api.deps import Principal, es_owner_o_master, get_principal, require
from core.api.errors import ApiError
from core.api.plan_limits import plan_limit_error, plan_limit_responses
from core.billing.enforcement import QuotaExceeded, enforce_growth
from core.db.models import (
    AccessEvent,
    AccountDevice,
    Admin,
    Conversation,
    Escalation,
    TenantUser,
)
from core.db.session import get_owned, get_session
from core.security.roles import actua_como_master
from core.shared.audit import record_audit
from core.shared.cuenta_actual import cuenta_actual
from core.shared.logger import get_logger
from core.shared.tiempo_negocio import a_local, zona_del_negocio
from pack_cobranza import en_campo, movimientos, rutas
from pack_cobranza.acceso import adoptar_legado
from pack_cobranza.admin import desde_de_liquidacion, inicio_del_dia
from pack_cobranza.checkin import radio_valido
from pack_cobranza.enlazar import enlazar_cliente, telefono_para_guardar
from pack_cobranza.permisos import GESTOR_PERMISOS
from pack_cobranza.recaudo import total_cobrado
from pack_cobranza.ubicacion import geolocalizar_cliente, geolocalizar_pendientes, limpiar_direccion

# Registra los providers de búsqueda global del pack (ADR-0096).
from . import search as _search  # noqa: F401
from . import sync as _sync  # noqa: F401
from .models import (
    Abono,
    AuditoriaCartera,
    Caja,
    CajaAjuste,
    CambioCliente,
    Cartera,
    CarteraApertura,
    CarteraConfig,
    CarteraEstadisticasSnapshot,
    CarteraNota,
    CarteraOptimizadaLog,
    Cliente,
    Cuota,
    Device,
    Gasto,
    Gestor,
    GestorPermiso,
    Inyeccion,
    Liquidacion,
    Pago,
    PosicionGestor,
    Prestamo,
    Promesa,
    ReglaNegociacion,
    ReporteDiario,
    SyncEvento,
    Visita,
)

PLUGIN_ID = "pack_cobranza"
router = APIRouter(prefix="/api/v1/pack/cobranza", tags=["pack · cobranza"])

PROMISE_STATUSES = ("pendiente", "cumplida", "incumplida")


async def _get_active(
    session: Any, model: type[Any], id_: uuid.UUID, tid: uuid.UUID
) -> Any | None:
    """Como `get_owned` pero excluye filas con soft delete (ADR-0001)."""
    obj = await get_owned(session, model, id_, tid)
    if obj is not None and getattr(obj, "deleted_at", None) is not None:
        return None
    return obj


# ------------------------------------------------------------------ resumen
class Kpi(BaseModel):
    label: str
    value: str


class Summary(BaseModel):
    kpis: list[Kpi]


@router.get("/summary", response_model=Summary)
async def cobranza_summary(
    principal: Annotated[Principal, Depends(require("pack_cobranza:resumen"))],
) -> Summary:
    tid = principal.tenant_id
    semana = datetime.now(UTC) - timedelta(days=7)
    mes = datetime.now(UTC) - timedelta(days=30)
    async with get_session() as session:
        carteras = (
            await session.execute(
                select(func.count())
                .select_from(Cartera)
                .where(Cartera.tenant_id == tid, Cartera.deleted_at.is_(None))
            )
        ).scalar_one()
        clientes = (
            await session.execute(
                select(func.count())
                .select_from(Cliente)
                .where(Cliente.tenant_id == tid, Cliente.deleted_at.is_(None))
            )
        ).scalar_one()
        prestamos = (
            await session.execute(
                select(func.count())
                .select_from(Prestamo)
                .where(
                    Prestamo.tenant_id == tid,
                    Prestamo.estatus == "vigente",
                    Prestamo.deleted_at.is_(None),
                )
            )
        ).scalar_one()
        saldo = (
            await session.execute(
                select(func.coalesce(func.sum(Cuota.valor_esperado), 0)).where(
                    Cuota.tenant_id == tid,
                    Cuota.estatus.in_(("pendiente", "atrasada")),
                    Cuota.deleted_at.is_(None),
                )
            )
        ).scalar_one()
        mora = (
            await session.execute(
                select(func.coalesce(func.sum(Cuota.valor_esperado), 0)).where(
                    Cuota.tenant_id == tid,
                    Cuota.estatus == "atrasada",
                    Cuota.deleted_at.is_(None),
                )
            )
        ).scalar_one()
        cobrado = await total_cobrado(session, tid, desde=semana)
        gastos = (
            await session.execute(
                select(func.coalesce(func.sum(Gasto.valor), 0)).where(
                    Gasto.tenant_id == tid,
                    Gasto.fecha_hora >= mes,
                    Gasto.estado == "activo",
                    Gasto.deleted_at.is_(None),
                )
            )
        ).scalar_one()

    def money(value: Any) -> str:
        return f"{Decimal(value):,.0f}".replace(",", ".")

    return Summary(
        kpis=[
            Kpi(label="Carteras", value=str(carteras)),
            Kpi(label="Clientes", value=str(clientes)),
            Kpi(label="Préstamos vigentes", value=str(prestamos)),
            Kpi(label="Saldo en cartera", value=money(saldo)),
            Kpi(label="Mora", value=money(mora)),
            Kpi(label="Cobrado (7 días)", value=money(cobrado)),
            Kpi(label="Gastos (30 días)", value=money(gastos)),
        ]
    )


# ------------------------------------------------------------------ reglas
AlcancePromesa = Literal["ambos", "vencido", "saldo_total"]


class Rules(BaseModel):
    max_dias_prorroga: int
    min_abono_pct: float
    max_reprogramaciones: int
    umbral_saldo_autonomo: float
    alcance_promesa: AlcancePromesa = Field(
        default="ambos",
        description="Alcances de la promesa de pago que acepta el asistente: lo vencido, el saldo total o ambos (HU-AOS-08).",
    )


class RulesUpdate(BaseModel):
    # Rangos explícitos: un negativo responde 422 con el campo marcado (antes se recortaba a 0
    # y el panel decía «guardado»). P0 de pruebas 2026-10-17.
    max_dias_prorroga: int = Field(default=15, ge=0, le=365)
    min_abono_pct: float = Field(default=10.0, ge=0, le=100, allow_inf_nan=False)
    max_reprogramaciones: int = Field(default=2, ge=0, le=100)
    umbral_saldo_autonomo: float = Field(default=0.0, ge=0, le=999_999_999_999, allow_inf_nan=False)
    alcance_promesa: AlcancePromesa | None = Field(
        default=None,
        description="Alcances de la promesa de pago (ambos, vencido o saldo_total). Si no se envía, se conserva el actual.",
    )


@router.get("/rules", response_model=Rules)
async def get_rules(
    principal: Annotated[Principal, Depends(require("pack_cobranza:reglas"))],
) -> Rules:
    async with get_session() as session:
        row = (
            await session.execute(
                select(ReglaNegociacion).where(ReglaNegociacion.tenant_id == principal.tenant_id)
            )
        ).scalar_one_or_none()
    return Rules(
        max_dias_prorroga=row.max_dias_prorroga if row else 15,
        min_abono_pct=float(row.min_abono_pct) if row else 10.0,
        max_reprogramaciones=row.max_reprogramaciones if row else 2,
        umbral_saldo_autonomo=float(row.umbral_saldo_autonomo) if row else 0.0,
        alcance_promesa=_alcance_de_reglas(row),
    )


def _alcance_de_reglas(row: ReglaNegociacion | None) -> AlcancePromesa:
    valor = row.alcance_promesa if row is not None else None
    if valor == "vencido" or valor == "saldo_total":
        return valor
    return "ambos"


@router.put("/rules", response_model=Rules)
async def save_rules(
    payload: RulesUpdate,
    principal: Annotated[Principal, Depends(require("pack_cobranza:reglas", write=True))],
) -> Rules:
    tid = principal.tenant_id
    async with get_session() as session:
        row = (
            await session.execute(
                select(ReglaNegociacion).where(ReglaNegociacion.tenant_id == tid)
            )
        ).scalar_one_or_none()
        if row is None:
            row = ReglaNegociacion(tenant_id=tid)
            session.add(row)
        row.max_dias_prorroga = max(0, payload.max_dias_prorroga)
        row.min_abono_pct = Decimal(str(max(0.0, payload.min_abono_pct)))
        row.max_reprogramaciones = max(0, payload.max_reprogramaciones)
        row.umbral_saldo_autonomo = Decimal(str(max(0.0, payload.umbral_saldo_autonomo)))
        if payload.alcance_promesa is not None:
            row.alcance_promesa = payload.alcance_promesa
    return await get_rules(principal)


# ------------------------------------------------------------------ carteras
class Portfolio(BaseModel):
    id: uuid.UUID
    nombre: str
    descripcion: str | None
    gestor: str | None
    gestor_id: uuid.UUID | None = None
    tipo_interes: float
    num_cuotas: int
    moneda: str
    estatus: str
    costo_cobro: float = 0.0


@router.get("/portfolios", response_model=list[Portfolio])
async def list_portfolios(
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras"))],
) -> list[Portfolio]:
    tid = principal.tenant_id
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    select(Cartera)
                    .where(Cartera.tenant_id == tid, Cartera.deleted_at.is_(None))
                    .order_by(Cartera.nombre)
                )
            )
            .scalars()
            .all()
        )
        gestores = (
            (
                await session.execute(
                    select(Gestor).where(Gestor.tenant_id == tid, Gestor.deleted_at.is_(None))
                )
            )
            .scalars()
            .all()
        )
    name_by_id = {g.id: f"{g.nombre} {g.apellido or ''}".strip() for g in gestores}
    return [
        _as_portfolio(c, name_by_id.get(c.gestor_id) if c.gestor_id else None) for c in rows
    ]


# ------------------------------------------------------------------ cobros
class Payment(BaseModel):
    id: uuid.UUID
    cliente: str
    valor: float
    metodo_pago: str
    registrado_por: str | None
    fecha_hora: datetime


@router.get("/payments", response_model=list[Payment])
async def list_payments(
    principal: Annotated[Principal, Depends(require("pack_cobranza:cobros"))],
) -> list[Payment]:
    tid = principal.tenant_id
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    select(Pago)
                    .where(Pago.tenant_id == tid, Pago.deleted_at.is_(None))
                    .order_by(Pago.fecha_hora.desc())
                    .limit(100)
                )
            )
            .scalars()
            .all()
        )
        clientes = (
            (
                await session.execute(
                    select(Cliente).where(Cliente.tenant_id == tid, Cliente.deleted_at.is_(None))
                )
            )
            .scalars()
            .all()
        )
    name_by_id = {c.id: f"{c.nombre} {c.apellido or ''}".strip() for c in clientes}
    return [
        Payment(
            id=p.id,
            cliente=name_by_id.get(p.cliente_id, "Cliente"),
            valor=float(p.valor or 0),
            metodo_pago=p.metodo_pago or "efectivo",
            registrado_por=p.registrado_por,
            fecha_hora=p.fecha_hora,
        )
        for p in rows
    ]


# ------------------------------------------------------------------ promesas
class Promise(BaseModel):
    id: uuid.UUID
    cliente: str
    fecha_prometida: date
    valor_prometido: float
    estado: str
    tipo: str
    creado_por: str
    alcance: str | None = Field(
        default=None,
        description="Por qué monto fue la promesa del asistente: vencido o saldo_total (null en las demás).",
    )


class PromiseStatusUpdate(BaseModel):
    estado: str


@router.get("/promises", response_model=list[Promise])
async def list_promises(
    principal: Annotated[Principal, Depends(require("pack_cobranza:promesas"))],
) -> list[Promise]:
    tid = principal.tenant_id
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    select(Promesa)
                    .where(Promesa.tenant_id == tid, Promesa.deleted_at.is_(None))
                    .order_by(Promesa.fecha_prometida.desc())
                    .limit(100)
                )
            )
            .scalars()
            .all()
        )
        clientes = (
            (
                await session.execute(
                    select(Cliente).where(Cliente.tenant_id == tid, Cliente.deleted_at.is_(None))
                )
            )
            .scalars()
            .all()
        )
    name_by_id = {c.id: f"{c.nombre} {c.apellido or ''}".strip() for c in clientes}
    return [
        Promise(
            id=p.id,
            cliente=name_by_id.get(p.cliente_id, "Cliente"),
            fecha_prometida=p.fecha_prometida,
            valor_prometido=float(p.valor_prometido or 0),
            estado=p.estado,
            tipo=p.tipo,
            creado_por=p.creado_por,
            alcance=p.alcance,
        )
        for p in rows
    ]


@router.post("/promises/{promise_id}/status", status_code=204)
async def update_promise_status(
    promise_id: uuid.UUID,
    payload: PromiseStatusUpdate,
    principal: Annotated[Principal, Depends(require("pack_cobranza:promesas", write=True))],
) -> Response:
    if payload.estado not in PROMISE_STATUSES:
        raise ApiError.bad_request(
            f"Estado inválido: {payload.estado}. Válidos: {', '.join(PROMISE_STATUSES)}",
            "invalid_status",
        )
    async with get_session() as session:
        row = await _get_active(session, Promesa, promise_id, principal.tenant_id)
        if row is None:
            raise ApiError.not_found("Promesa no encontrada.")
        row.estado = payload.estado
    return Response(status_code=204)


# ------------------------------------------------------------------ gestores
class Collector(BaseModel):
    id: uuid.UUID
    nombre: str
    correo: str | None
    telefono: str | None
    codigo: str | None
    estatus: str


@router.get("/collectors", response_model=list[Collector])
async def list_collectors(
    principal: Annotated[Principal, Depends(require("pack_cobranza:gestores"))],
) -> list[Collector]:
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    select(Gestor)
                    .where(
                        Gestor.tenant_id == principal.tenant_id,
                        Gestor.deleted_at.is_(None),
                    )
                    .order_by(Gestor.nombre)
                )
            )
            .scalars()
            .all()
        )
    return [
        Collector(
            id=g.id,
            nombre=f"{g.nombre} {g.apellido or ''}".strip(),
            correo=g.correo,
            telefono=g.telefono,
            codigo=g.codigo,
            estatus=g.estatus,
        )
        for g in rows
    ]


# ------------------------------------------------------------------ monitoreo
class Monitoring(BaseModel):
    conversaciones: int
    escalaciones: int
    promesas_pendientes: int
    promesas_cumplidas: int
    promesas_incumplidas: int
    ultimas_promesas: list[Promise]


def _name_by_id(rows: list[Cliente]) -> dict[uuid.UUID, str]:
    return {c.id: f"{c.nombre} {c.apellido or ''}".strip() for c in rows}


def _as_promise(row: Promesa, cliente: str) -> Promise:
    return Promise(
        id=row.id,
        cliente=cliente,
        fecha_prometida=row.fecha_prometida,
        valor_prometido=float(row.valor_prometido or 0),
        estado=row.estado,
        tipo=row.tipo,
        creado_por=row.creado_por,
        alcance=row.alcance,
    )


@router.get("/monitoring", response_model=Monitoring)
async def monitoring(
    principal: Annotated[Principal, Depends(require("pack_cobranza:monitoreo"))],
) -> Monitoring:
    tid = principal.tenant_id
    async with get_session() as session:
        conversaciones = (
            await session.execute(
                select(func.count())
                .select_from(Conversation)
                .where(Conversation.tenant_id == tid, Conversation.deleted_at.is_(None))
            )
        ).scalar_one()
        escalaciones = (
            await session.execute(
                select(func.count())
                .select_from(Escalation)
                .where(Escalation.tenant_id == tid, Escalation.deleted_at.is_(None))
            )
        ).scalar_one()
        rows = (
            (
                await session.execute(
                    select(Promesa)
                    .where(Promesa.tenant_id == tid, Promesa.deleted_at.is_(None))
                    .order_by(Promesa.created_at.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        clientes = (
            (
                await session.execute(
                    select(Cliente).where(Cliente.tenant_id == tid, Cliente.deleted_at.is_(None))
                )
            )
            .scalars()
            .all()
        )
    nombres = _name_by_id(clientes)
    return Monitoring(
        conversaciones=conversaciones,
        escalaciones=escalaciones,
        promesas_pendientes=sum(1 for p in rows if p.estado == "pendiente"),
        promesas_cumplidas=sum(1 for p in rows if p.estado == "cumplida"),
        promesas_incumplidas=sum(1 for p in rows if p.estado == "incumplida"),
        ultimas_promesas=[_as_promise(p, nombres.get(p.cliente_id, "—")) for p in rows],
    )


# ------------------------------------------------------------------ alertas
class AccessAttempt(BaseModel):
    fecha: str
    gestor: str
    resultado: str
    motivo: str
    imei: str
    critico: bool


class Alerts(BaseModel):
    total: int
    denegados: int
    items: list[AccessAttempt]


# Los wrappers de dispositivos y alertas conviven una release con las pantallas viejas del panel; las
# nuevas usan `/api/v1/access/*` (ADR-0174). Fecha orientativa del retiro.
log = get_logger(__name__)
_SUNSET = "Thu, 31 Dec 2026 23:59:59 GMT"


def _deprecar(response: Response, sucesor: str) -> None:
    response.headers["Deprecation"] = "true"
    response.headers["Sunset"] = _SUNSET
    response.headers["Link"] = f'<{sucesor}>; rel="successor-version"'


async def _acceso_a(principal: Principal, nueva: str, vieja: str) -> str | None:
    """Acceso a la sección nueva del core o a la vieja del pack. Si la nueva tiene una fila explícita
    (aunque sea `none`) manda ella: negarla en la grilla de Colaboradores no se salta con la vieja."""
    acceso = await effective_access(principal.admin, nueva, principal.tenant_id)
    if acceso is not None:
        return acceso
    if await _filas_explicitas(principal.admin.id, principal.tenant_id, [nueva]):
        return None
    return await effective_access(principal.admin, vieja, principal.tenant_id)


def _require_dispositivos(*, write: bool = False) -> Any:
    """Acepta la sección nueva del core (`devices`) o, si no tiene fila explícita, la vieja del pack
    (`pack_cobranza:dispositivos`): nadie gana ni pierde acceso por este cambio (ADR-0174)."""

    async def dependency(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
        if principal.admin.role == "master":
            return principal
        acceso = await _acceso_a(principal, "devices", "pack_cobranza:dispositivos")
        if acceso is None or (write and acceso != "write"):
            raise ApiError.forbidden("Sin permiso para la sección 'devices'.")
        return principal

    return dependency


def _require_alertas() -> Any:
    async def dependency(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
        if principal.admin.role == "master":
            return principal
        if await _acceso_a(principal, "access_alerts", "pack_cobranza:alertas") is None:
            raise ApiError.forbidden("Sin permiso para la sección 'access_alerts'.")
        return principal

    return dependency


_MOTIVO_EVENTO: dict[str, str] = {
    "login_fallido": "contraseña incorrecta",
    "login_bloqueado": "cuenta bloqueada por intentos",
    "dispositivo_nuevo": "equipo nuevo registrado",
    "dispositivo_pendiente": "equipo pendiente de aprobación",
    "dispositivo_aprobado": "equipo aprobado",
    "dispositivo_bloqueado_usado": "dispositivo bloqueado",
    "acceso_denegado_politica": "acceso denegado por la política",
    "dispositivo_sin_id": "equipo sin identificador",
    "dispositivo_compartido": "equipo compartido con otra cuenta",
    "politica_cambiada": "política cambiada",
    "acceso_master": "acceso del administrador de plataforma",
    "legado_pack": "registro anterior",
}


def _fecha(valor: datetime | None) -> str:
    return valor.isoformat() if valor else ""


async def _nombres_de_gestores(session: Any, tid: uuid.UUID) -> dict[uuid.UUID, str]:
    """`admin_id → nombre` de los perfiles de gestor del negocio."""
    gestores = (
        (await session.execute(select(Gestor).where(Gestor.tenant_id == tid, Gestor.admin_id.is_not(None), Gestor.deleted_at.is_(None))))
        .scalars()
        .all()
    )
    return {g.admin_id: f"{g.nombre} {g.apellido or ''}".strip() for g in gestores}


@router.get("/alerts", response_model=Alerts, deprecated=True)
async def list_alerts(
    response: Response,
    principal: Annotated[Principal, Depends(_require_alertas())],
) -> Alerts:
    """Wrapper de `GET /api/v1/access/events` con la forma anterior (ADR-0174)."""
    _deprecar(response, "/api/v1/access/events")
    tid = principal.tenant_id
    async with get_session() as session:
        nombres = await _nombres_de_gestores(session, tid)
        rows = (
            (
                await session.execute(
                    select(AccessEvent)
                    .where(
                        AccessEvent.tenant_id == tid,
                        AccessEvent.deleted_at.is_(None),
                        AccessEvent.admin_id.in_(list(nombres)),
                    )
                    .order_by(AccessEvent.occurred_at.desc(), AccessEvent.id.desc())
                    .limit(100)
                )
            )
            .scalars()
            .all()
        )
    items = [
        AccessAttempt(
            fecha=_fecha(r.occurred_at),
            gestor=nombres.get(r.admin_id, "—") if r.admin_id else "—",
            resultado="ok" if r.severidad == "info" else "denegado",
            motivo=_MOTIVO_EVENTO.get(r.tipo, r.tipo),
            imei=sufijo(r.device_id) or "",
            critico=r.severidad != "info",
        )
        for r in rows
    ]
    return Alerts(
        total=len(items),
        denegados=sum(1 for i in items if i.critico),
        items=items,
    )


# ------------------------------------------------------------------ auditoría
class AuditRow(BaseModel):
    fecha: str
    entidad: str
    entidad_id: str
    operacion: str
    antes: dict[str, Any] | None
    despues: dict[str, Any] | None
    actor: str
    motivo: str


class AuditLog(BaseModel):
    entidades: list[str]
    operaciones: list[str]
    filas: list[AuditRow]


@router.get("/audit", response_model=AuditLog)
async def audit_log(
    principal: Annotated[Principal, Depends(require("pack_cobranza:auditoria"))],
    entidad: str = "",
    operacion: str = "",
    desde: str = "",
    hasta: str = "",
) -> AuditLog:
    tid = principal.tenant_id
    query = select(AuditoriaCartera).where(AuditoriaCartera.tenant_id == tid)
    if entidad:
        query = query.where(AuditoriaCartera.entidad == entidad)
    if operacion:
        query = query.where(AuditoriaCartera.operacion == operacion)
    for valor, es_desde in ((desde, True), (hasta, False)):
        if not valor:
            continue
        try:
            dia = date.fromisoformat(valor)
        except ValueError:
            continue
        limite = datetime.combine(
            dia if es_desde else dia + timedelta(days=1), datetime.min.time(), tzinfo=UTC
        )
        query = (
            query.where(AuditoriaCartera.created_at >= limite)
            if es_desde
            else query.where(AuditoriaCartera.created_at < limite)
        )
    async with get_session() as session:
        filas = (
            (await session.execute(query.order_by(AuditoriaCartera.created_at.desc()).limit(200)))
            .scalars()
            .all()
        )
        ids = {r.actor_id for r in filas if r.actor_id is not None}
        personas = {
            # Una cuenta de plataforma no deja su nombre ni su correo a la vista del negocio.
            a.id: "Soporte de la plataforma" if actua_como_master(a) else (a.nombre or "").strip() or a.email
            for a in ((await session.execute(select(Admin).where(Admin.id.in_(ids)))).scalars().all() if ids else ())
        }
        entidades = sorted(
            e
            for (e,) in (
                await session.execute(
                    select(AuditoriaCartera.entidad)
                    .where(AuditoriaCartera.tenant_id == tid)
                    .distinct()
                )
            ).all()
            if e
        )
        operaciones = sorted(
            o
            for (o,) in (
                await session.execute(
                    select(AuditoriaCartera.operacion)
                    .where(AuditoriaCartera.tenant_id == tid)
                    .distinct()
                )
            ).all()
            if o
        )
    return AuditLog(
        entidades=entidades,
        operaciones=operaciones,
        filas=[
            AuditRow(
                fecha=r.created_at.isoformat() if r.created_at else "",
                entidad=r.entidad,
                entidad_id=str(r.entidad_id)[:8],
                operacion=r.operacion,
                antes=r.valores_antes,
                despues=r.valores_despues,
                actor=personas.get(r.actor_id) or r.actor_rol or "—",
                motivo=r.motivo or "",
            )
            for r in filas
        ],
    )


# ---------------------------------------------------------------- dispositivos
class DeviceRow(BaseModel):
    id: uuid.UUID
    codigo: str
    gestor: str
    imei: str
    whatsapp: str
    estado: str
    vinculado: str


class AttemptRow(BaseModel):
    resultado: str
    motivo: str
    imei: str
    fecha: str


class SyncRow(BaseModel):
    fecha: str
    tipo: str
    estado: str
    gestor: str
    evento: str
    critico: bool


class Devices(BaseModel):
    pendientes: int
    eventos_error: int
    dispositivos: list[DeviceRow]
    intentos: list[AttemptRow]
    eventos: list[SyncRow]


def _audit(
    session: Any,
    tid: uuid.UUID,
    entidad: str,
    entidad_id: uuid.UUID,
    operacion: str,
    *,
    antes: dict[str, Any] | None = None,
    despues: dict[str, Any] | None = None,
    motivo: str | None = None,
) -> None:
    session.add(
        AuditoriaCartera(
            tenant_id=tid,
            entidad=entidad,
            entidad_id=entidad_id,
            operacion=operacion,
            valores_antes=antes,
            valores_despues=despues,
            motivo=motivo,
            actor_rol="admin",
            actor_id=cuenta_actual(),
        )
    )


@router.get("/devices", response_model=Devices, deprecated=True)
async def list_devices(
    response: Response,
    principal: Annotated[Principal, Depends(_require_dispositivos())],
) -> Devices:
    """Wrapper de `GET /api/v1/access/devices` con la forma anterior (ADR-0174): los equipos de los
    gestores salen del core (ids del core) y los dispositivos v1 (código + API key) siguen en el pack."""
    _deprecar(response, "/api/v1/access/devices")
    tid = principal.tenant_id
    async with get_session() as session:
        gestores = (
            (
                await session.execute(
                    select(Gestor).where(
                        Gestor.tenant_id == tid, Gestor.admin_id.is_not(None), Gestor.deleted_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        )
        por_cuenta = {g.admin_id: g for g in gestores}
        # Red de seguridad de `pack_cobranza_0018`: lo que la migración no haya copiado se adopta aquí.
        for g in gestores:
            await adoptar_legado(session, tid, g)
        filas = (
            (
                await session.execute(
                    select(AccountDevice)
                    .where(
                        AccountDevice.tenant_id == tid,
                        AccountDevice.deleted_at.is_(None),
                        AccountDevice.admin_id.in_(list(por_cuenta)),
                    )
                    .order_by(AccountDevice.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        devices_pack = (
            (
                await session.execute(
                    select(Device)
                    .where(Device.tenant_id == tid, Device.deleted_at.is_(None))
                    .order_by(Device.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        v1 = [d for d in devices_pack if d.gestor_id is None]
        origen_pack = {d.id: d.whatsapp_number for d in devices_pack}
        contactos = {
            e.device_row_id: (e.detalle or {}).get("contacto")
            for e in (
                (
                    await session.execute(
                        select(AccessEvent)
                        .where(
                            AccessEvent.tenant_id == tid,
                            AccessEvent.device_row_id.in_([f.id for f in filas]),
                            AccessEvent.tipo.in_(("dispositivo_pendiente", "dispositivo_nuevo")),
                        )
                        .order_by(AccessEvent.occurred_at)
                    )
                )
                .scalars()
                .all()
            )
            if e.detalle and e.detalle.get("contacto")
        }
        eventos_acceso = (
            (
                await session.execute(
                    select(AccessEvent)
                    .where(
                        AccessEvent.tenant_id == tid,
                        AccessEvent.deleted_at.is_(None),
                        AccessEvent.admin_id.in_(list(por_cuenta)),
                    )
                    .order_by(AccessEvent.occurred_at.desc(), AccessEvent.id.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        eventos = (
            (
                await session.execute(
                    select(SyncEvento)
                    .where(SyncEvento.tenant_id == tid)
                    .order_by(SyncEvento.created_at.desc())
                    .limit(50)
                )
            )
            .scalars()
            .all()
        )
    nombres = {a: f"{g.nombre} {g.apellido or ''}".strip() for a, g in por_cuenta.items()}
    por_gestor = {g.id: nombres[g.admin_id] for g in gestores}
    por_device = {d.id: por_gestor.get(d.gestor_id, "—") if d.gestor_id else "—" for d in devices_pack}
    filas_out = [
        DeviceRow(
            id=f.id,
            codigo=str(f.id)[:8],
            gestor=nombres.get(f.admin_id, "—"),
            imei=sufijo(f.device_id) or "",  # el id completo permite suplantar el equipo (como en el core)
            whatsapp=contactos.get(f.id) or origen_pack.get(f.legacy_pack_device_id) or "",
            estado=f.estado,
            vinculado=_fecha(f.aprobado_at),
        )
        for f in filas
    ] + [
        DeviceRow(
            id=d.id,
            codigo=d.codigo,
            gestor="—",
            imei=d.imei or "",
            whatsapp=d.whatsapp_number or "",
            estado=d.estado,
            vinculado=_fecha(d.fecha_vinculacion),
        )
        for d in v1
    ]
    return Devices(
        pendientes=sum(1 for d in filas_out if d.estado == "pendiente"),
        eventos_error=sum(1 for e in eventos if e.estado != "aplicado"),
        dispositivos=filas_out,
        intentos=[
            AttemptRow(
                resultado="ok" if i.severidad == "info" else "denegado",
                motivo=_MOTIVO_EVENTO.get(i.tipo, i.tipo),
                imei=sufijo(i.device_id) or "",
                fecha=_fecha(i.occurred_at),
            )
            for i in eventos_acceso
        ],
        eventos=[
            SyncRow(
                fecha=_fecha(e.created_at),
                tipo=e.tipo,
                estado=e.estado,
                gestor=por_device.get(e.device_id, "—") if e.device_id else "—",
                evento=(e.evento_id_cliente or "")[:8],
                critico=e.estado != "aplicado",
            )
            for e in eventos
        ],
    )


class DeviceStatusUpdate(BaseModel):
    estado: str


DEVICE_STATUSES = ("activo", "pendiente", "bloqueado")


@router.post("/devices/{device_id}/status", status_code=204, deprecated=True)
async def set_device_status(
    device_id: uuid.UUID,
    payload: DeviceStatusUpdate,
    principal: Annotated[Principal, Depends(_require_dispositivos(write=True))],
    llamante: Annotated[str | None, Header(alias="X-Device-Id")] = None,
) -> Response:
    """Wrapper de las acciones de `/api/v1/access/devices/{id}` (ADR-0174): `activo` aprueba o reactiva,
    `bloqueado` bloquea la cuenta en ese equipo. El id es el de la fila del core (o el de un dispositivo v1)."""
    if payload.estado not in DEVICE_STATUSES:
        raise ApiError.bad_request(
            f"Estado inválido: {payload.estado}. Válidos: {', '.join(DEVICE_STATUSES)}",
            "invalid_status",
        )
    tid = principal.tenant_id
    auditoria: tuple[str, uuid.UUID] | None = None
    try:
        async with get_session() as session:
            cuentas_de_gestor = list(await _nombres_de_gestores(session, tid))
            fila = (
                await session.execute(
                    select(AccountDevice).where(
                        AccountDevice.tenant_id == tid,
                        AccountDevice.id == device_id,
                        AccountDevice.admin_id.in_(cuentas_de_gestor),
                        AccountDevice.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if fila is not None:
                auditoria = await _transicion_core(
                    session, principal, fila, payload.estado, (llamante or "").strip() or None
                )
            else:
                device = await _get_active(session, Device, device_id, tid)
                if device is None or device.gestor_id is not None:
                    raise ApiError.not_found("Dispositivo no encontrado.")
                # Dispositivo v1 (código + API key): sin cuenta, sigue en el pack.
                device.estado = payload.estado
                if payload.estado == "activo" and device.fecha_vinculacion is None:
                    device.fecha_vinculacion = datetime.now(UTC)
                _audit(
                    session,
                    tid,
                    "dispositivo",
                    device.id,
                    "editar",
                    despues={"estado": payload.estado},
                    motivo="Aprobación de dispositivo",
                )
    except AccesoError as exc:
        raise ApiError(exc.status, exc.code, exc.message, details=exc.details) from exc
    if auditoria is not None:
        await record_audit(
            f"admin:{principal.admin.email}",
            auditoria[0],
            input_data={"device_row_id": str(auditoria[1]), "via": "pack_cobranza"},
        )
    respuesta = Response(status_code=204)
    _deprecar(respuesta, "/api/v1/access/devices")
    return respuesta


async def _transicion_core(
    session: Any,
    principal: Principal,
    fila: AccountDevice,
    destino: str,
    llamante_device_id: str | None,
) -> tuple[str, uuid.UUID] | None:
    """Aplica `destino` con las reglas del core; devuelve (acción, id) a auditar, o None si no cambia."""
    if destino == fila.estado:
        return None
    comunes = {
        "tenant_id": principal.tenant_id,
        "device_row_id": fila.id,
        "actor_admin_id": principal.admin.id,
        "actor_es_owner_o_master": es_owner_o_master(principal),
    }
    if destino == "activo":
        await accesos.aprobar(session, esperado=fila.estado, canal="panel_apk", **comunes)
        return "dispositivo_aprobado", fila.id
    if destino == "bloqueado":
        await accesos.bloquear(
            session,
            esperado=fila.estado,
            motivo=None,
            alcance="cuenta",
            llamante_device_id=llamante_device_id,
            **comunes,
        )
        return "dispositivo_bloqueado", fila.id
    raise AccesoError(400, "transicion_invalida", "Un equipo no vuelve a pendiente.")


# ------------------------------------------------------------------ reportes
class ReportRow(BaseModel):
    cartera: str
    clientes: int
    prestamos: int
    saldo: float
    vencidas: int
    cobrado: float
    caja: float
    gastos: float


class Liquidation(BaseModel):
    cartera: str
    fecha: date
    periodo: str
    cobrado: float
    gastos: float
    comision: float


class Reports(BaseModel):
    filas: list[ReportRow]
    liquidaciones: list[Liquidation]


@router.get("/reports", response_model=Reports)
async def reports(
    principal: Annotated[Principal, Depends(require("pack_cobranza:reportes"))],
) -> Reports:
    tid = principal.tenant_id
    async with get_session() as session:
        carteras = (
            (
                await session.execute(
                    select(Cartera)
                    .where(Cartera.tenant_id == tid, Cartera.deleted_at.is_(None))
                    .order_by(Cartera.nombre)
                )
            )
            .scalars()
            .all()
        )
        filas: list[ReportRow] = []
        for c in carteras:
            n_clientes = (
                await session.execute(
                    select(func.count())
                    .select_from(Cliente)
                    .where(
                        Cliente.tenant_id == tid,
                        Cliente.cartera_id == c.id,
                        Cliente.deleted_at.is_(None),
                    )
                )
            ).scalar_one()
            prestamos = (
                (
                    await session.execute(
                        select(Prestamo).where(
                            Prestamo.tenant_id == tid,
                            Prestamo.cartera_id == c.id,
                            Prestamo.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            saldo = sum((p.saldo for p in prestamos), Decimal(0))
            vencidas = (
                await session.execute(
                    select(func.count())
                    .select_from(Cuota)
                    .join(Prestamo, Cuota.prestamo_id == Prestamo.id)
                    .where(
                        Cuota.tenant_id == tid,
                        Prestamo.cartera_id == c.id,
                        Cuota.estatus != "pagada",
                        Cuota.fecha_vencimiento < date.today(),
                        Cuota.deleted_at.is_(None),
                    )
                )
            ).scalar_one()
            cobrado = await total_cobrado(session, tid, clientes=[p.cliente_id for p in prestamos])
            gastos = (
                await session.execute(
                    select(func.coalesce(func.sum(Gasto.valor), 0)).where(
                        Gasto.tenant_id == tid,
                        Gasto.cartera_id == c.id,
                        Gasto.deleted_at.is_(None),
                    )
                )
            ).scalar_one()
            caja = (
                await session.execute(
                    select(Caja).where(Caja.tenant_id == tid, Caja.cartera_id == c.id)
                )
            ).scalar_one_or_none()
            filas.append(
                ReportRow(
                    cartera=c.nombre,
                    clientes=int(n_clientes),
                    prestamos=len(prestamos),
                    saldo=float(saldo),
                    vencidas=int(vencidas),
                    cobrado=float(cobrado),
                    caja=float(caja.saldo_actual) if caja is not None else 0.0,
                    gastos=float(gastos),
                )
            )
        liquidaciones = (
            (
                await session.execute(
                    select(Liquidacion)
                    .where(Liquidacion.tenant_id == tid, Liquidacion.deleted_at.is_(None))
                    .order_by(Liquidacion.fecha.desc())
                    .limit(12)
                )
            )
            .scalars()
            .all()
        )
    nombres = {c.id: c.nombre for c in carteras}
    return Reports(
        filas=filas,
        liquidaciones=[
            Liquidation(
                cartera=nombres.get(liq.cartera_id, "—"),
                fecha=liq.fecha,
                periodo=liq.periodo,
                cobrado=float(liq.total_cobrado or 0),
                gastos=float(liq.total_gastos or 0),
                comision=float(liq.comision_valor or 0),
            )
            for liq in liquidaciones
        ],
    )


# ------------------------------------------------------- detalle de cartera
class PortfolioCaja(BaseModel):
    saldo_inicial: float
    saldo_actual: float
    actualizado: str


class Injection(BaseModel):
    fecha: str
    valor: float
    comentario: str
    estado: str


class Expense(BaseModel):
    id: uuid.UUID
    fecha: str
    descripcion: str
    valor: float
    aprobado: bool


class EstadisticaSnapshot(BaseModel):
    fecha: date
    datos: dict[str, Any]


class ReporteDiarioOut(BaseModel):
    fecha: str
    cobrado: float
    prestado: float
    visitados: int
    sin_pago: int
    inicio: str
    fin: str


class PortfolioDetail(BaseModel):
    id: uuid.UUID
    nombre: str
    descripcion: str | None
    gestor: str | None
    tipo_interes: float
    num_cuotas: int
    moneda: str
    estatus: str
    clientes: int
    prestamos: int
    saldo: float
    # KPIs del clásico (cartera_estadisticas): mora, cobrado de los últimos 30
    # días y gastos activos totales.
    mora: float = 0.0
    cobrado_30d: float = 0.0
    gastos_total: float = 0.0
    reportes_diarios: list[ReporteDiarioOut] = []
    caja: PortfolioCaja
    liquidaciones: list[Liquidation]
    inyecciones: list[Injection]
    gastos: list[Expense]
    estadisticas: list[EstadisticaSnapshot] = []


@router.get("/portfolios/{cartera_id}", response_model=PortfolioDetail)
async def portfolio_detail(
    cartera_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras"))],
) -> PortfolioDetail:
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        gestor = (
            await session.execute(
                select(Gestor).where(Gestor.tenant_id == tid, Gestor.id == cartera.gestor_id)
            )
        ).scalar_one_or_none() if cartera.gestor_id else None
        clientes = (
            await session.execute(
                select(func.count())
                .select_from(Cliente)
                .where(
                    Cliente.tenant_id == tid,
                    Cliente.cartera_id == cartera.id,
                    Cliente.deleted_at.is_(None),
                )
            )
        ).scalar_one()
        prestamos = (
            (
                await session.execute(
                    select(Prestamo).where(
                        Prestamo.tenant_id == tid,
                        Prestamo.cartera_id == cartera.id,
                        Prestamo.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        caja = (
            await session.execute(
                select(Caja).where(Caja.tenant_id == tid, Caja.cartera_id == cartera.id)
            )
        ).scalar_one_or_none()
        liquidaciones = (
            (
                await session.execute(
                    select(Liquidacion)
                    .where(
                        Liquidacion.tenant_id == tid,
                        Liquidacion.cartera_id == cartera.id,
                        Liquidacion.deleted_at.is_(None),
                    )
                    .order_by(Liquidacion.fecha.desc())
                    .limit(12)
                )
            )
            .scalars()
            .all()
        )
        inyecciones = (
            (
                await session.execute(
                    select(Inyeccion)
                    .where(
                        Inyeccion.tenant_id == tid,
                        Inyeccion.cartera_id == cartera.id,
                        Inyeccion.deleted_at.is_(None),
                    )
                    .order_by(Inyeccion.fecha_hora.desc())
                    .limit(10)
                )
            )
            .scalars()
            .all()
        )
        gastos = (
            (
                await session.execute(
                    select(Gasto)
                    .where(
                        Gasto.tenant_id == tid,
                        Gasto.cartera_id == cartera.id,
                        Gasto.deleted_at.is_(None),
                    )
                    .order_by(Gasto.fecha_hora.desc())
                    .limit(10)
                )
            )
            .scalars()
            .all()
        )
        snapshots = (
            (
                await session.execute(
                    select(CarteraEstadisticasSnapshot)
                    .where(
                        CarteraEstadisticasSnapshot.tenant_id == tid,
                        CarteraEstadisticasSnapshot.cartera_id == cartera.id,
                    )
                    .order_by(CarteraEstadisticasSnapshot.fecha.desc())
                    .limit(30)
                )
            )
            .scalars()
            .all()
        )
        desde_mes = datetime.now(UTC) - timedelta(days=30)
        prestamo_ids = select(Prestamo.id).where(
            Prestamo.tenant_id == tid,
            Prestamo.cartera_id == cartera.id,
            Prestamo.deleted_at.is_(None),
        )
        mora = (
            await session.execute(
                select(func.coalesce(func.sum(Cuota.valor_esperado), 0)).where(
                    Cuota.tenant_id == tid,
                    Cuota.prestamo_id.in_(prestamo_ids),
                    Cuota.estatus == "atrasada",
                    Cuota.deleted_at.is_(None),
                )
            )
        ).scalar_one()
        cobrado_30d = await total_cobrado(session, tid, desde=desde_mes, prestamos=prestamo_ids)
        gastos_total = (
            await session.execute(
                select(func.coalesce(func.sum(Gasto.valor), 0)).where(
                    Gasto.tenant_id == tid,
                    Gasto.cartera_id == cartera.id,
                    Gasto.estado == "activo",
                    Gasto.deleted_at.is_(None),
                )
            )
        ).scalar_one()
        reportes = (
            (
                await session.execute(
                    select(ReporteDiario)
                    .where(
                        ReporteDiario.tenant_id == tid,
                        ReporteDiario.cartera_id == cartera.id,
                    )
                    .order_by(ReporteDiario.fecha.desc())
                    .limit(14)
                )
            )
            .scalars()
            .all()
        )
    return PortfolioDetail(
        id=cartera.id,
        nombre=cartera.nombre,
        descripcion=cartera.descripcion,
        gestor=f"{gestor.nombre} {gestor.apellido or ''}".strip() if gestor else None,
        tipo_interes=float(cartera.tipo_interes or 0),
        num_cuotas=int(cartera.num_cuotas or 1),
        moneda=cartera.moneda or "COP",
        estatus=cartera.estatus,
        clientes=int(clientes),
        prestamos=len(prestamos),
        saldo=float(sum((p.saldo for p in prestamos), Decimal(0))),
        mora=float(mora or 0),
        cobrado_30d=float(cobrado_30d or 0),
        gastos_total=float(gastos_total or 0),
        reportes_diarios=[
            ReporteDiarioOut(
                fecha=r.fecha.isoformat(),
                cobrado=float(r.cobrado or 0),
                prestado=float(r.prestado or 0),
                visitados=len(r.clientes_visitados or []),
                sin_pago=len(r.clientes_sin_pago or []),
                inicio=r.hora_inicio or "",
                fin=r.hora_fin or "",
            )
            for r in reportes
        ],
        caja=PortfolioCaja(
            saldo_inicial=float(caja.saldo_inicial) if caja else 0.0,
            saldo_actual=float(caja.saldo_actual) if caja else 0.0,
            actualizado=caja.updated_at.isoformat() if caja and caja.updated_at else "",
        ),
        liquidaciones=[
            Liquidation(
                cartera=cartera.nombre,
                fecha=liq.fecha,
                periodo=liq.periodo,
                cobrado=float(liq.total_cobrado or 0),
                gastos=float(liq.total_gastos or 0),
                comision=float(liq.comision_valor or 0),
            )
            for liq in liquidaciones
        ],
        inyecciones=[
            Injection(
                fecha=i.fecha_hora.strftime("%Y-%m-%d") if i.fecha_hora else "",
                valor=float(i.valor or 0),
                comentario=i.comentario or "",
                estado=i.estado,
            )
            for i in inyecciones
        ],
        gastos=[
            Expense(
                id=g.id,
                fecha=g.fecha_hora.strftime("%Y-%m-%d") if g.fecha_hora else "",
                descripcion=g.descripcion,
                valor=float(g.valor or 0),
                aprobado=bool(g.aprobado),
            )
            for g in gastos
        ],
        estadisticas=[
            EstadisticaSnapshot(fecha=snap.fecha, datos=snap.datos or {}) for snap in snapshots
        ],
    )


# ------------------------------------------------------- CRUD de carteras
class PortfolioIn(BaseModel):
    nombre: str
    descripcion: str = ""
    gestor_id: uuid.UUID | None = None
    tipo_interes: float = 0.0
    num_cuotas: int = 1
    moneda: str = "COP"
    costo_cobro: float = 0.0


def _as_portfolio(row: Cartera, gestor: str | None) -> Portfolio:
    return Portfolio(
        id=row.id,
        nombre=row.nombre,
        descripcion=row.descripcion,
        gestor=gestor,
        gestor_id=row.gestor_id,
        tipo_interes=float(row.tipo_interes or 0),
        num_cuotas=int(row.num_cuotas or 1),
        moneda=row.moneda or "COP",
        estatus=row.estatus,
        costo_cobro=float(row.costo_cobro or 0),
    )


async def _portfolio_values(
    session: Any, payload: PortfolioIn, *, tid: uuid.UUID
) -> dict[str, Any]:
    """Valida y normaliza el alta/edición de cartera (mismos campos que el clásico)."""
    nombre = payload.nombre.strip()
    if not nombre:
        raise ApiError.bad_request("El nombre es obligatorio.", "missing_name")
    if payload.gestor_id is not None and await _get_active(
        session, Gestor, payload.gestor_id, tid
    ) is None:
        raise ApiError.bad_request("El gestor indicado no existe.", "invalid_gestor")
    if payload.num_cuotas < 1:
        raise ApiError.bad_request("El número de cuotas debe ser al menos 1.", "invalid_installments")
    if payload.tipo_interes < 0 or payload.costo_cobro < 0:
        raise ApiError.bad_request("Interés y costo de cobro no pueden ser negativos.", "invalid_amount")
    return {
        "nombre": nombre,
        "descripcion": payload.descripcion.strip(),
        "gestor_id": payload.gestor_id,
        "tipo_interes": Decimal(str(payload.tipo_interes)),
        "num_cuotas": payload.num_cuotas,
        "moneda": payload.moneda.strip() or "COP",
        "costo_cobro": Decimal(str(payload.costo_cobro)),
    }


async def _gestor_nombre(session: Any, gestor_id: uuid.UUID | None, tid: uuid.UUID) -> str | None:
    if gestor_id is None:
        return None
    gestor = (
        await session.execute(select(Gestor).where(Gestor.tenant_id == tid, Gestor.id == gestor_id))
    ).scalar_one_or_none()
    return f"{gestor.nombre} {gestor.apellido or ''}".strip() if gestor else None


@router.post("/portfolios", response_model=Portfolio, status_code=201)
async def create_portfolio(
    payload: PortfolioIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Portfolio:
    tid = principal.tenant_id
    async with get_session() as session:
        values = await _portfolio_values(session, payload, tid=tid)
        cartera = Cartera(tenant_id=tid, **values)
        session.add(cartera)
        await session.flush()
        # Paridad con el clásico: cada cartera nace con su fila de configuración.
        session.add(CarteraConfig(tenant_id=tid, cartera_id=cartera.id))
        _audit(session, tid, "cartera", cartera.id, "crear", despues={"nombre": values["nombre"]})
        gestor = await _gestor_nombre(session, cartera.gestor_id, cartera.tenant_id)
        return _as_portfolio(cartera, gestor)


@router.put("/portfolios/{cartera_id}", response_model=Portfolio)
async def update_portfolio(
    cartera_id: uuid.UUID,
    payload: PortfolioIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Portfolio:
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        values = await _portfolio_values(session, payload, tid=tid)
        for campo, valor in values.items():
            setattr(cartera, campo, valor)
        _audit(session, tid, "cartera", cartera.id, "editar", despues={"nombre": values["nombre"]})
        return _as_portfolio(cartera, await _gestor_nombre(session, cartera.gestor_id, cartera.tenant_id))


@router.delete("/portfolios/{cartera_id}", status_code=204)
async def delete_portfolio(
    cartera_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Response:
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        if motivo := await movimientos.motivo_para_no_eliminar(session, cartera):
            raise ApiError(409, "cartera_con_deuda", motivo)
        cartera.deleted_at = datetime.now(UTC)
        _audit(session, tid, "cartera", cartera.id, "eliminar", despues={"nombre": cartera.nombre})
    return Response(status_code=204)


# ------------------------------------------------------- CRUD de gestores
class CollectorIn(BaseModel):
    nombre: str
    apellido: str = ""
    correo: str = ""
    telefono: str = ""
    codigo: str = ""
    password: str = ""


def _as_collector(row: Gestor) -> Collector:
    return Collector(
        id=row.id,
        nombre=f"{row.nombre} {row.apellido or ''}".strip(),
        correo=row.correo,
        telefono=row.telefono,
        codigo=row.codigo,
        estatus=row.estatus,
    )


def _collector_values(payload: CollectorIn) -> dict[str, str]:
    nombre = payload.nombre.strip()
    if not nombre:
        raise ApiError.bad_request("El nombre es obligatorio.", "missing_name")
    return {
        "nombre": nombre,
        "apellido": payload.apellido.strip(),
        "correo": (payload.correo or "").strip().lower(),
        "telefono": (payload.telefono or "").strip(),
        "codigo": (payload.codigo or "").strip(),
    }


@router.post("/collectors", status_code=201, responses=plan_limit_responses("colaboradores"))
async def create_collector(
    payload: CollectorIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:gestores", write=True))],
) -> dict[str, Any]:
    """Alta del gestor: crea su cuenta del core (Admin + TenantUser) y su perfil (ADR-0066).

    Si la identidad ya existe (mismo correo), no se duplica: se crea una **invitación**
    que el usuario debe aceptar y se devuelve `{"resultado": "invitado"}` (ADR-0081).
    """
    tid = principal.tenant_id
    correo = (payload.correo or "").strip().lower()
    password = payload.password or ""
    if not correo or not password:
        raise ApiError.bad_request("Correo y contraseña son obligatorios.", "missing_credentials")
    if len(password) < 8:
        raise ApiError.bad_request("La contraseña debe tener al menos 8 caracteres.", "weak_password")
    async with get_session() as session:
        existente = (
            await session.execute(select(Admin).where(Admin.email == correo))
        ).scalar_one_or_none()
        if existente is not None:
            from core.admin.invitations_service import crear_invitacion
            from core.security.roles import es_tester

            if es_tester(principal.admin):
                # Invitar una cuenta existente a un negocio es gestionar cuentas (ADR-0134).
                raise ApiError(409, "conflict", "Ese correo ya tiene una cuenta. Un tester solo crea gestores con una cuenta nueva.")
            try:
                error = await crear_invitacion(
                    tenant_id=tid,
                    admin_id=existente.id,
                    invited_by=principal.admin.id,
                    role="colaborador",
                    pack_roles=["pack_cobranza:gestor"],
                )
            except QuotaExceeded as exc:
                raise plan_limit_error(exc) from None
            if error is not None:
                raise ApiError.bad_request(error, "invitation_error")
            return {"resultado": "invitado"}
        values = _collector_values(payload)
        try:
            # Tope de colaboradores del plan (D-35, ADR-0142): un gestor es un colaborador.
            await enforce_growth(tid, "colaboradores", session=session)
        except QuotaExceeded as exc:
            raise plan_limit_error(exc) from None
        admin = Admin(email=correo, password_hash=hash_password(password), role="colaborador")
        session.add(admin)
        await session.flush()
        session.add(TenantUser(tenant_id=tid, admin_id=admin.id, role="colaborador"))
        gestor = Gestor(tenant_id=tid, admin_id=admin.id, **values)
        session.add(gestor)
        await session.flush()
        _audit(session, tid, "gestor", gestor.id, "crear", despues={"correo": correo})
        return {"resultado": "creado", "collector": _as_collector(gestor).model_dump()}


@router.put("/collectors/{collector_id}", response_model=Collector)
async def update_collector(
    collector_id: uuid.UUID,
    payload: CollectorIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:gestores", write=True))],
) -> Collector:
    tid = principal.tenant_id
    async with get_session() as session:
        gestor = await _get_active(session, Gestor, collector_id, tid)
        if gestor is None:
            raise ApiError.not_found("Gestor no encontrado.")
        for campo, valor in _collector_values(payload).items():
            setattr(gestor, campo, valor)
        _audit(session, tid, "gestor", gestor.id, "editar", despues={"correo": gestor.correo})
        return _as_collector(gestor)


@router.delete("/collectors/{collector_id}", status_code=204)
async def delete_collector(
    collector_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:gestores", write=True))],
) -> Response:
    tid = principal.tenant_id
    async with get_session() as session:
        gestor = await _get_active(session, Gestor, collector_id, tid)
        if gestor is None:
            raise ApiError.not_found("Gestor no encontrado.")
        admin_id, alta = gestor.admin_id, gestor.created_at
        gestor.deleted_at = datetime.now(UTC)
        _audit(session, tid, "gestor", gestor.id, "eliminar", despues={"correo": gestor.correo})
    if admin_id is not None and es_owner_o_master(principal) and await _solo_era_gestor(admin_id, tid, alta):
        # La cuenta se creó con el gestor: se da de baja con él (ADR-0198) y se recupera desde Equipo.
        from core.admin.collaborators_service import delete_collaborator

        if motivo := await delete_collaborator(
            actor=principal.admin, admin_id=admin_id, current_tenant_id=tid, reason="Gestor eliminado en Cobranza"
        ):
            log.info("cobranza_gestor_eliminado_cuenta_activa", admin_id=str(admin_id), motivo=motivo)
    return Response(status_code=204)


async def _solo_era_gestor(admin_id: uuid.UUID, tid: uuid.UUID, alta: datetime) -> bool:
    """La cuenta nació con el gestor, es colaboradora solo de este negocio y nadie le dio otro permiso ni otro perfil.

    Ante la duda (un pack que no responde) la cuenta se conserva."""
    from core.admin.collaborators_service import target_allowed_for_owner
    from core.plugin_manager import plugin_manager

    async with get_session() as session:
        cuenta = await session.get(Admin, admin_id)
    if cuenta is None or abs(alta - cuenta.created_at) > timedelta(minutes=1):
        return False
    if not await target_allowed_for_owner(admin_id, tid) or await _filas_explicitas(admin_id, tid):
        return False
    try:
        for modulo in plugin_manager.list_modules():
            if (await modulo.collaborator_profiles(tid, [admin_id])).get(admin_id):
                return False
    except Exception:
        log.warning("cobranza_gestor_perfiles_fallo", admin_id=str(admin_id), exc_info=True)
        return False
    return True


# ------------------------------------------------------- CRUD de clientes
RISK_COLORS = ("blanco", "azul", "rojo")


class ClientIn(BaseModel):
    nombre: str
    apellido: str = ""
    telefono: str = ""
    tipo_documento: str = ""
    numero_documento: str = ""
    negocio: str = ""
    cartera_id: uuid.UUID
    tope_maximo_deuda: float = 0.0
    color_riesgo: str = "blanco"
    # None = no tocar; "" = borrar (HU-COB-01).
    direccion_negocio: str | None = None
    direccion_domicilio: str | None = None


class ClientRow(BaseModel):
    id: uuid.UUID
    nombre: str
    apellido: str
    telefono: str
    tipo_documento: str
    numero_documento: str
    negocio: str
    cartera: str
    cartera_id: uuid.UUID
    tope_maximo_deuda: float
    color_riesgo: str
    direccion_negocio: str = ""
    direccion_domicilio: str = ""
    geo_estado: str = "sin_direccion"
    geo_motivo: str | None = None
    latitud: float | None = None
    longitud: float | None = None


def _as_client(row: Cliente, cartera: str) -> ClientRow:
    return ClientRow(
        id=row.id,
        nombre=row.nombre,
        apellido=row.apellido or "",
        telefono=row.telefono_whatsapp or "",
        tipo_documento=row.tipo_documento or "",
        numero_documento=row.numero_documento or "",
        negocio=row.negocio or "",
        cartera=cartera,
        cartera_id=row.cartera_id,
        tope_maximo_deuda=float(row.tope_maximo_deuda or 0),
        color_riesgo=row.color_riesgo or "blanco",
        direccion_negocio=row.direccion_negocio or "",
        direccion_domicilio=row.direccion_domicilio or "",
        geo_estado=row.geo_estado or "sin_direccion",
        geo_motivo=row.geo_motivo,
        latitud=row.lat,
        longitud=row.lng,
    )


async def _client_values(session: Any, payload: ClientIn, *, tid: uuid.UUID) -> dict[str, Any]:
    nombre = payload.nombre.strip()
    if not nombre:
        raise ApiError.bad_request("El nombre es obligatorio.", "missing_name")
    if await _get_active(session, Cartera, payload.cartera_id, tid) is None:
        raise ApiError.bad_request("La cartera indicada no existe.", "invalid_portfolio")
    if payload.color_riesgo not in RISK_COLORS:
        raise ApiError.bad_request(
            f"Color inválido: {payload.color_riesgo}. Válidos: {', '.join(RISK_COLORS)}",
            "invalid_risk_color",
        )
    if payload.tope_maximo_deuda < 0:
        raise ApiError.bad_request("El tope de deuda no puede ser negativo.", "invalid_amount")
    values: dict[str, Any] = {
        "nombre": nombre,
        "apellido": payload.apellido.strip(),
        "telefono_whatsapp": payload.telefono.strip(),
        "tipo_documento": payload.tipo_documento.strip(),
        "numero_documento": payload.numero_documento.strip(),
        "negocio": payload.negocio.strip(),
        "cartera_id": payload.cartera_id,
        "tope_maximo_deuda": Decimal(str(payload.tope_maximo_deuda)),
        "color_riesgo": payload.color_riesgo,
    }
    if payload.direccion_negocio is not None:
        values["direccion_negocio"] = limpiar_direccion(payload.direccion_negocio)
    if payload.direccion_domicilio is not None:
        values["direccion_domicilio"] = limpiar_direccion(payload.direccion_domicilio)
    return values


async def _cartera_nombre(session: Any, cartera_id: uuid.UUID, tid: uuid.UUID | None = None) -> str:
    consulta = select(Cartera).where(Cartera.id == cartera_id)
    if tid is not None:
        consulta = consulta.where(Cartera.tenant_id == tid)
    cartera = (await session.execute(consulta)).scalar_one_or_none()
    return cartera.nombre if cartera else "—"


@router.get("/clients", response_model=list[ClientRow])
async def list_clients(
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes"))],
    cartera_id: uuid.UUID | None = None,
    q: str = "",
) -> list[ClientRow]:
    tid = principal.tenant_id
    query = select(Cliente).where(Cliente.tenant_id == tid, Cliente.deleted_at.is_(None))
    if cartera_id is not None:
        query = query.where(Cliente.cartera_id == cartera_id)
    texto = q.strip()
    if texto:
        like = f"%{texto}%"
        query = query.where(
            or_(
                Cliente.nombre.ilike(like),
                Cliente.apellido.ilike(like),
                Cliente.numero_documento.ilike(like),
            )
        )
    async with get_session() as session:
        rows = (
            (await session.execute(query.order_by(Cliente.nombre).limit(300))).scalars().all()
        )
        carteras = (
            (
                await session.execute(
                    select(Cartera).where(Cartera.tenant_id == tid)
                )
            )
            .scalars()
            .all()
        )
    nombres = {c.id: c.nombre for c in carteras}
    return [_as_client(c, nombres.get(c.cartera_id, "—")) for c in rows]


@router.post("/clients", response_model=ClientRow, status_code=201)
async def create_client(
    payload: ClientIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes", write=True))],
) -> ClientRow:
    tid = principal.tenant_id
    async with get_session() as session:
        values = await _client_values(session, payload, tid=tid)
        values["telefono_whatsapp"] = telefono_para_guardar(values["telefono_whatsapp"]) or ""
        cliente = Cliente(tenant_id=tid, **values)
        await geolocalizar_cliente(tid, cliente, direccion_cambio=True)
        session.add(cliente)
        await session.flush()
        await enlazar_cliente(session, cliente)
        _audit(session, tid, "cliente", cliente.id, "crear", despues={"nombre": values["nombre"]})
        return _as_client(cliente, await _cartera_nombre(session, cliente.cartera_id, tid))


class GeolocateOut(BaseModel):
    ubicados: int
    sin_ubicar: int
    pendientes: int


@router.post("/portfolios/{cartera_id}/clients/geolocate", response_model=GeolocateOut)
async def geolocate_clients(
    cartera_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes", write=True))],
) -> GeolocateOut:
    """Ubica en el mapa a los clientes de la cartera que quedaron `pendiente` (p. ej. tras importar)."""
    tid = principal.tenant_id
    async with get_session() as session:
        if await _get_active(session, Cartera, cartera_id, tid) is None:
            raise ApiError.not_found("Cartera no encontrada.")
    return GeolocateOut(**await geolocalizar_pendientes(tid, cartera_id=cartera_id, limite=40))


@router.put("/clients/{client_id}", response_model=ClientRow)
async def update_client(
    client_id: uuid.UUID,
    payload: ClientIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes", write=True))],
) -> ClientRow:
    tid = principal.tenant_id
    async with get_session() as session:
        cliente = await _get_active(session, Cliente, client_id, tid)
        if cliente is None:
            raise ApiError.not_found("Cliente no encontrado.")
        values = await _client_values(session, payload, tid=tid)
        direccion_anterior = cliente.direccion_negocio
        for campo, valor in values.items():
            setattr(cliente, campo, valor)
        await geolocalizar_cliente(
            tid, cliente, direccion_cambio=cliente.direccion_negocio != direccion_anterior
        )
        _audit(session, tid, "cliente", cliente.id, "editar", despues={"nombre": values["nombre"]})
        return _as_client(cliente, await _cartera_nombre(session, cliente.cartera_id, tid))


@router.delete("/clients/{client_id}", status_code=204)
async def delete_client(
    client_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes", write=True))],
) -> Response:
    tid = principal.tenant_id
    async with get_session() as session:
        cliente = await _get_active(session, Cliente, client_id, tid)
        if cliente is None:
            raise ApiError.not_found("Cliente no encontrado.")
        if motivo := await movimientos.motivo_para_no_eliminar(session, cliente):
            raise ApiError(409, "cliente_con_deuda", motivo)
        cliente.deleted_at = datetime.now(UTC)
        _audit(session, tid, "cliente", cliente.id, "eliminar", despues={"nombre": cliente.nombre})
    return Response(status_code=204)


# ------------------------------------------------- ficha del cliente (3.2)
class Installment(BaseModel):
    id: uuid.UUID
    numero: int
    valor: float
    vence: date
    estatus: str


class Loan(BaseModel):
    id: uuid.UUID
    valor: float
    saldo: float
    num_cuotas: int
    tipo_interes: float
    fecha_otorgado: date
    estatus: str
    cuotas: list[Installment]


class ClientMovement(BaseModel):
    id: uuid.UUID
    tipo: str
    fecha: str
    valor: float
    metodo: str


class ClientDetail(BaseModel):
    cliente: ClientRow
    prestamos: list[Loan]
    movimientos: list[ClientMovement]
    cambios: list[ClientChange] = []


async def _caja_de(session: Any, tid: uuid.UUID, cartera_id: uuid.UUID) -> Caja:
    """Caja de la cartera, creándola si no existe (paridad con el clásico)."""
    caja = (
        await session.execute(
            select(Caja).where(Caja.tenant_id == tid, Caja.cartera_id == cartera_id)
        )
    ).scalar_one_or_none()
    if caja is None:
        caja = Caja(
            tenant_id=tid, cartera_id=cartera_id, saldo_inicial=Decimal(0), saldo_actual=Decimal(0)
        )
        session.add(caja)
        await session.flush()
    return caja


@router.get("/clients/{client_id}", response_model=ClientDetail)
async def client_detail(
    client_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes"))],
) -> ClientDetail:
    tid = principal.tenant_id
    async with get_session() as session:
        cliente = await _get_active(session, Cliente, client_id, tid)
        if cliente is None:
            raise ApiError.not_found("Cliente no encontrado.")
        prestamos = (
            (
                await session.execute(
                    select(Prestamo)
                    .where(
                        Prestamo.tenant_id == tid,
                        Prestamo.cliente_id == cliente.id,
                        Prestamo.deleted_at.is_(None),
                    )
                    .order_by(Prestamo.fecha_otorgado.desc())
                )
            )
            .scalars()
            .all()
        )
        cuotas = (
            (
                await session.execute(
                    select(Cuota)
                    .where(
                        Cuota.tenant_id == tid,
                        Cuota.prestamo_id.in_([p.id for p in prestamos]) if prestamos else False,
                        Cuota.deleted_at.is_(None),
                    )
                    .order_by(Cuota.numero_cuota)
                )
            )
            .scalars()
            .all()
        )
        pagos = (
            (
                await session.execute(
                    select(Pago)
                    .where(
                        Pago.tenant_id == tid,
                        Pago.cliente_id == cliente.id,
                        Pago.deleted_at.is_(None),
                    )
                    .order_by(Pago.fecha_hora.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        cambios = (
            (
                await session.execute(
                    select(CambioCliente)
                    .where(
                        CambioCliente.tenant_id == tid,
                        CambioCliente.cliente_id == cliente.id,
                        CambioCliente.estado == "pendiente",
                    )
                    .order_by(CambioCliente.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        abonos = (
            (
                await session.execute(
                    select(Abono)
                    .where(
                        Abono.tenant_id == tid,
                        Abono.cliente_id == cliente.id,
                        Abono.deleted_at.is_(None),
                    )
                    .order_by(Abono.fecha_hora.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        cartera = await _cartera_nombre(session, cliente.cartera_id)
    por_prestamo: dict[uuid.UUID, list[Installment]] = {}
    for c in cuotas:
        por_prestamo.setdefault(c.prestamo_id, []).append(
            Installment(
                id=c.id,
                numero=c.numero_cuota,
                valor=float(c.valor_esperado or 0),
                vence=c.fecha_vencimiento,
                estatus=c.estatus,
            )
        )
    movimientos = [
        ClientMovement(
            id=p.id,
            tipo="pago",
            fecha=p.fecha_hora.isoformat() if p.fecha_hora else "",
            valor=float(p.valor or 0),
            metodo=p.metodo_pago or "",
        )
        for p in pagos
    ] + [
        ClientMovement(
            id=a.id,
            tipo="abono",
            fecha=a.fecha_hora.isoformat() if a.fecha_hora else "",
            valor=float(a.valor or 0),
            metodo=a.metodo_pago or "",
        )
        for a in abonos
    ]
    movimientos.sort(key=lambda m: m.fecha, reverse=True)
    return ClientDetail(
        cliente=_as_client(cliente, cartera),
        cambios=[_as_change(c) for c in cambios],
        prestamos=[
            Loan(
                id=p.id,
                valor=float(p.valor or 0),
                saldo=float(p.saldo or 0),
                num_cuotas=int(p.num_cuotas or 0),
                tipo_interes=float(p.tipo_interes or 0),
                fecha_otorgado=p.fecha_otorgado,
                estatus=p.estatus,
                cuotas=por_prestamo.get(p.id, []),
            )
            for p in prestamos
        ],
        movimientos=movimientos[:20],
    )


class LoanIn(BaseModel):
    valor: float
    num_cuotas: int = 1
    tipo_interes: float = 0.0
    dias_entre_cuotas: int = 1
    fecha_otorgado: date | None = None


@router.post("/clients/{client_id}/loans", response_model=Loan, status_code=201)
async def create_loan(
    client_id: uuid.UUID,
    payload: LoanIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes", write=True))],
) -> Loan:
    """Crea el préstamo, su plan de cuotas y descuenta el desembolso de la caja."""
    tid = principal.tenant_id
    if payload.valor <= 0:
        raise ApiError.bad_request("El valor del préstamo debe ser mayor a cero.", "invalid_amount")
    if payload.num_cuotas < 1:
        raise ApiError.bad_request("El número de cuotas debe ser al menos 1.", "invalid_installments")
    if payload.tipo_interes < 0:
        raise ApiError.bad_request("El interés no puede ser negativo.", "invalid_rate")
    if payload.dias_entre_cuotas < 1:
        raise ApiError.bad_request("Los días entre cuotas deben ser al menos 1.", "invalid_days")
    fecha = payload.fecha_otorgado or date.today()
    async with get_session() as session:
        cliente = await _get_active(session, Cliente, client_id, tid)
        if cliente is None:
            raise ApiError.not_found("Cliente no encontrado.")
        valor = Decimal(str(payload.valor))
        interes = Decimal(str(payload.tipo_interes))
        total = (valor * (Decimal(1) + interes / Decimal(100))).quantize(Decimal("1"))
        cuota_valor = (total / payload.num_cuotas).quantize(Decimal("1"))
        prestamo = Prestamo(
            tenant_id=tid,
            cliente_id=cliente.id,
            cartera_id=cliente.cartera_id,
            valor=valor,
            saldo=total,
            num_cuotas=payload.num_cuotas,
            tipo_interes=interes,
            dias_entre_cuotas=payload.dias_entre_cuotas,
            fecha_otorgado=fecha,
        )
        session.add(prestamo)
        await session.flush()
        cuotas = [
            Cuota(
                tenant_id=tid,
                prestamo_id=prestamo.id,
                numero_cuota=i,
                valor_esperado=cuota_valor,
                fecha_vencimiento=fecha + timedelta(days=i * payload.dias_entre_cuotas),
            )
            for i in range(1, payload.num_cuotas + 1)
        ]
        session.add_all(cuotas)
        caja = await _caja_de(session, tid, cliente.cartera_id)
        caja.saldo_actual = (caja.saldo_actual or Decimal(0)) - valor
        _audit(
            session,
            tid,
            "prestamo",
            prestamo.id,
            "crear",
            despues={
                "valor": float(valor),
                "num_cuotas": payload.num_cuotas,
                "cliente_id": str(cliente.id),
            },
        )
        return Loan(
            id=prestamo.id,
            valor=float(prestamo.valor or 0),
            saldo=float(prestamo.saldo or 0),
            num_cuotas=prestamo.num_cuotas,
            tipo_interes=float(prestamo.tipo_interes or 0),
            fecha_otorgado=prestamo.fecha_otorgado,
            estatus=prestamo.estatus,
            cuotas=[
                Installment(
                    id=c.id,
                    numero=c.numero_cuota,
                    valor=float(c.valor_esperado or 0),
                    vence=c.fecha_vencimiento,
                    estatus=c.estatus,
                )
                for c in cuotas
            ],
        )


class PaymentIn(BaseModel):
    valor: float
    metodo_pago: str = "efectivo"
    cuota_id: uuid.UUID | None = None


@router.post("/loans/{loan_id}/payments", status_code=204)
async def register_loan_payment(
    loan_id: uuid.UUID,
    payload: PaymentIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes", write=True))],
) -> Response:
    """Registra el pago: marca la cuota, baja el saldo y suma a la caja."""
    if payload.valor <= 0:
        raise ApiError.bad_request("El valor del pago debe ser mayor a cero.", "invalid_amount")
    tid = principal.tenant_id
    async with get_session() as session:
        prestamo = await _get_active(session, Prestamo, loan_id, tid)
        if prestamo is None:
            raise ApiError.not_found("Préstamo no encontrado.")
        cuota = (
            await _get_active(session, Cuota, payload.cuota_id, tid) if payload.cuota_id else None
        )
        if payload.cuota_id and (cuota is None or cuota.prestamo_id != prestamo.id):
            raise ApiError.bad_request("La cuota no pertenece a este préstamo.", "invalid_installment")
        valor = Decimal(str(payload.valor))
        if movimientos.excede_saldo(prestamo, valor):
            raise ApiError.bad_request("El pago es mayor al saldo del préstamo.", "exceeds_balance")
        if cuota is not None:
            await movimientos.marcar_pago_de_cuota(session, cuota, valor)  # antes del Pago: no lo cuenta dos veces
        session.add(
            Pago(
                tenant_id=tid,
                cliente_id=prestamo.cliente_id,
                prestamo_id=prestamo.id,
                cuota_id=cuota.id if cuota else None,
                valor=valor,
                metodo_pago=payload.metodo_pago or "efectivo",
                registrado_por=principal.admin.email,
            )
        )
        prestamo.saldo = (prestamo.saldo or Decimal(0)) - valor
        await movimientos.sincronizar_estatus(session, prestamo)
        caja = await _caja_de(session, tid, prestamo.cartera_id)
        caja.saldo_actual = (caja.saldo_actual or Decimal(0)) + valor
        _audit(
            session,
            tid,
            "pago",
            prestamo.id,
            "crear",
            despues={
                "valor": float(valor),
                "metodo": payload.metodo_pago,
                "cuota_id": str(cuota.id) if cuota else None,
            },
        )
    return Response(status_code=204)


class CreditIn(BaseModel):
    valor: float
    metodo_pago: str = "efectivo"


@router.post("/loans/{loan_id}/credits", status_code=204)
async def register_loan_credit(
    loan_id: uuid.UUID,
    payload: CreditIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes", write=True))],
) -> Response:
    """Abono al préstamo sin cuota: baja el saldo y suma a la caja."""
    if payload.valor <= 0:
        raise ApiError.bad_request("El valor del abono debe ser mayor a cero.", "invalid_amount")
    tid = principal.tenant_id
    async with get_session() as session:
        prestamo = await _get_active(session, Prestamo, loan_id, tid)
        if prestamo is None:
            raise ApiError.not_found("Préstamo no encontrado.")
        valor = Decimal(str(payload.valor))
        if movimientos.excede_saldo(prestamo, valor):
            raise ApiError.bad_request("El abono es mayor al saldo del préstamo.", "exceeds_balance")
        session.add(
            Abono(
                tenant_id=tid,
                prestamo_id=prestamo.id,
                cliente_id=prestamo.cliente_id,
                valor=valor,
                metodo_pago=payload.metodo_pago or "efectivo",
                registrado_por=principal.admin.email,
            )
        )
        prestamo.saldo = (prestamo.saldo or Decimal(0)) - valor
        await movimientos.sincronizar_estatus(session, prestamo)
        caja = await _caja_de(session, tid, prestamo.cartera_id)
        caja.saldo_actual = (caja.saldo_actual or Decimal(0)) + valor
        _audit(
            session,
            tid,
            "abono",
            prestamo.id,
            "crear",
            despues={"valor": float(valor), "metodo": payload.metodo_pago},
        )
    return Response(status_code=204)


# ---------------------------------------- cuotas y abonos (cierre de 3.2)
class InstallmentIn(BaseModel):
    valor: float
    vence: date
    estatus: str = "pendiente"


INSTALLMENT_STATUSES = ("pendiente", "pagada", "atrasada", "parcial")


@router.put("/installments/{installment_id}", response_model=Installment)
async def update_installment(
    installment_id: uuid.UUID,
    payload: InstallmentIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes", write=True))],
) -> Installment:
    if payload.valor <= 0:
        raise ApiError.bad_request("El valor de la cuota debe ser mayor a cero.", "invalid_amount")
    estatus = payload.estatus if payload.estatus in INSTALLMENT_STATUSES else "pendiente"
    tid = principal.tenant_id
    async with get_session() as session:
        cuota = await _get_active(session, Cuota, installment_id, tid)
        if cuota is None:
            raise ApiError.not_found("Cuota no encontrada.")
        antes = {
            "valor": float(cuota.valor_esperado or 0),
            "vence": cuota.fecha_vencimiento.isoformat(),
            "estatus": cuota.estatus,
        }
        await movimientos.ajustar_saldo_por_cuota(
            session, cuota, valor=Decimal(str(payload.valor)), estatus=estatus
        )
        cuota.valor_esperado = Decimal(str(payload.valor))
        cuota.fecha_vencimiento = payload.vence
        cuota.estatus = estatus
        _audit(
            session,
            tid,
            "cuota",
            cuota.id,
            "editar",
            antes=antes,
            despues={"valor": payload.valor, "vence": payload.vence.isoformat(), "estatus": estatus},
        )
        return Installment(
            id=cuota.id,
            numero=cuota.numero_cuota,
            valor=float(cuota.valor_esperado or 0),
            vence=cuota.fecha_vencimiento,
            estatus=cuota.estatus,
        )


@router.delete("/installments/{installment_id}", status_code=204)
async def delete_installment(
    installment_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes", write=True))],
) -> Response:
    tid = principal.tenant_id
    async with get_session() as session:
        cuota = await _get_active(session, Cuota, installment_id, tid)
        if cuota is None:
            raise ApiError.not_found("Cuota no encontrada.")
        await movimientos.ajustar_saldo_por_cuota(session, cuota, eliminar=True)
        cuota.deleted_at = datetime.now(UTC)
        _audit(
            session,
            tid,
            "cuota",
            cuota.id,
            "eliminar",
            antes={"valor": float(cuota.valor_esperado or 0), "numero": cuota.numero_cuota},
        )
    return Response(status_code=204)


@router.delete("/credits/{credit_id}", status_code=204)
async def delete_credit(
    credit_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes", write=True))],
) -> Response:
    tid = principal.tenant_id
    async with get_session() as session:
        abono = await _get_active(session, Abono, credit_id, tid)
        if abono is None:
            raise ApiError.not_found("Abono no encontrado.")
        abono.deleted_at = datetime.now(UTC)
        await movimientos.revertir_movimiento(session, tid, abono)
        _audit(
            session,
            tid,
            "abono",
            abono.id,
            "eliminar",
            antes={"valor": float(abono.valor or 0)},
        )
    return Response(status_code=204)


# ------------------------------------------------------------ caja (3.3)
class CashAdjustment(BaseModel):
    valor_nuevo: float
    motivo: str


@router.get("/portfolios/{cartera_id}/cash", response_model=PortfolioCaja)
async def get_cash(
    cartera_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras"))],
) -> PortfolioCaja:
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        caja = (
            await session.execute(
                select(Caja).where(Caja.tenant_id == tid, Caja.cartera_id == cartera.id)
            )
        ).scalar_one_or_none()
    return PortfolioCaja(
        saldo_inicial=float(caja.saldo_inicial) if caja else 0.0,
        saldo_actual=float(caja.saldo_actual) if caja else 0.0,
        actualizado=caja.updated_at.isoformat() if caja and caja.updated_at else "",
    )


@router.post("/portfolios/{cartera_id}/cash/adjustment", status_code=204)
async def adjust_cash(
    cartera_id: uuid.UUID,
    payload: CashAdjustment,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Response:
    """Ajuste manual de caja: deja el saldo en el valor indicado y registra el motivo."""
    motivo = payload.motivo.strip()
    if not motivo:
        raise ApiError.bad_request("Indica el motivo del ajuste.", "missing_reason")
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        caja = await _caja_de(session, tid, cartera.id)
        anterior = caja.saldo_actual or Decimal(0)
        nuevo = Decimal(str(payload.valor_nuevo))
        caja.saldo_actual = nuevo
        session.add(
            CajaAjuste(
                tenant_id=tid,
                caja_id=caja.id,
                valor_anterior=anterior,
                valor_nuevo=nuevo,
                motivo=motivo,
                actor_rol="admin",
            )
        )
        _audit(
            session,
            tid,
            "caja",
            caja.id,
            "editar",
            antes={"saldo": float(anterior)},
            despues={"saldo": float(nuevo)},
            motivo=motivo,
        )
    return Response(status_code=204)


@router.post("/portfolios/{cartera_id}/cash/closing", status_code=204)
async def close_cash(
    cartera_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Response:
    """Cierre del día: genera el snapshot de la cartera (liquidación)."""
    from pack_cobranza.jobs import snapshot_cartera

    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        await snapshot_cartera(session, tid, cartera)
    return Response(status_code=204)


@router.post("/portfolios/{cartera_id}/cash/opening", status_code=204)
async def open_cash(
    cartera_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Response:
    """Apertura del día: marca la hora de inicio de la jornada de la cartera."""
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        session.add(
            CarteraApertura(
                tenant_id=tid,
                cartera_id=cartera.id,
                fecha=date.today(),
                hora_inicio=datetime.now(UTC).strftime("%H:%M"),
            )
        )
    return Response(status_code=204)


class PositionIn(BaseModel):
    lat: float
    lng: float


@router.post("/portfolios/{cartera_id}/position", status_code=204)
async def register_position(
    cartera_id: uuid.UUID,
    payload: PositionIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Response:
    """Posición del gestor (se usa desde la app de campo; aquí queda disponible)."""
    if not (-90 <= payload.lat <= 90) or not (-180 <= payload.lng <= 180):
        raise ApiError.bad_request("Coordenadas fuera de rango.", "invalid_coordinates")
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        session.add(
            PosicionGestor(
                tenant_id=tid, cartera_id=cartera.id, lat=payload.lat, lng=payload.lng
            )
        )
    return Response(status_code=204)


class InjectionIn(BaseModel):
    valor: float
    comentario: str = ""


@router.post("/portfolios/{cartera_id}/injections", response_model=Injection, status_code=201)
async def create_injection(
    cartera_id: uuid.UUID,
    payload: InjectionIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Injection:
    """Aporte de capital a la cartera: crea la inyección y suma a la caja."""
    if payload.valor <= 0:
        raise ApiError.bad_request("El valor de la inyección debe ser mayor a cero.", "invalid_amount")
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        valor = Decimal(str(payload.valor))
        inyeccion = Inyeccion(
            tenant_id=tid,
            cartera_id=cartera.id,
            valor=valor,
            comentario=payload.comentario.strip() or None,
        )
        session.add(inyeccion)
        await session.flush()
        caja = await _caja_de(session, tid, cartera.id)
        caja.saldo_actual = (caja.saldo_actual or Decimal(0)) + valor
        _audit(
            session,
            tid,
            "inyeccion",
            inyeccion.id,
            "crear",
            despues={"valor": float(valor)},
            motivo="Aporte de capital",
        )
        return Injection(
            fecha=inyeccion.fecha_hora.strftime("%Y-%m-%d") if inyeccion.fecha_hora else "",
            valor=float(inyeccion.valor or 0),
            comentario=inyeccion.comentario or "",
            estado=inyeccion.estado,
        )


class LiquidationIn(BaseModel):
    periodo: str = "diario"


LIQUIDATION_PERIODS = ("diario", "semanal", "quincenal", "mensual")


@router.post("/portfolios/{cartera_id}/liquidations", response_model=Liquidation, status_code=201)
async def create_liquidation(
    cartera_id: uuid.UUID,
    payload: LiquidationIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Liquidation:
    """Genera la liquidación del período (misma cuenta que el panel clásico)."""
    periodo = payload.periodo if payload.periodo in LIQUIDATION_PERIODS else "diario"
    tid = principal.tenant_id
    zona = await zona_del_negocio(tid)
    hoy = a_local(datetime.now(UTC), zona).date()
    desde = desde_de_liquidacion(periodo, hoy)
    desde_dt = inicio_del_dia(desde, zona)
    hoy_dt = inicio_del_dia(hoy, zona)
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        prestamo_ids = select(Prestamo.id).where(
            Prestamo.tenant_id == tid, Prestamo.cartera_id == cartera.id
        )
        cobrado = await total_cobrado(session, tid, desde=desde_dt, prestamos=prestamo_ids)
        prestado = Decimal(
            (
                await session.execute(
                    select(func.coalesce(func.sum(Prestamo.valor), 0)).where(
                        Prestamo.tenant_id == tid,
                        Prestamo.cartera_id == cartera.id,
                        Prestamo.fecha_otorgado >= desde,
                        Prestamo.deleted_at.is_(None),
                    )
                )
            ).scalar_one()
            or 0
        )
        gastos = Decimal(
            (
                await session.execute(
                    select(func.coalesce(func.sum(Gasto.valor), 0)).where(
                        Gasto.tenant_id == tid,
                        Gasto.cartera_id == cartera.id,
                        Gasto.estado == "activo",
                        Gasto.deleted_at.is_(None),
                    )
                )
            ).scalar_one()
            or 0
        )
        inyeccion = Decimal(
            (
                await session.execute(
                    select(func.coalesce(func.sum(Inyeccion.valor), 0)).where(
                        Inyeccion.tenant_id == tid,
                        Inyeccion.cartera_id == cartera.id,
                        Inyeccion.deleted_at.is_(None),
                    )
                )
            ).scalar_one()
            or 0
        )
        suma_cartera = Decimal(
            (
                await session.execute(
                    select(func.coalesce(func.sum(Prestamo.saldo), 0)).where(
                        Prestamo.tenant_id == tid,
                        Prestamo.cartera_id == cartera.id,
                        Prestamo.estatus == "vigente",
                        Prestamo.deleted_at.is_(None),
                    )
                )
            ).scalar_one()
            or 0
        )
        estimado = Decimal(
            (
                await session.execute(
                    select(func.coalesce(func.sum(Cuota.valor_esperado), 0)).where(
                        Cuota.tenant_id == tid,
                        Cuota.prestamo_id.in_(prestamo_ids),
                        Cuota.estatus.in_(("pendiente", "atrasada")),
                        Cuota.fecha_vencimiento <= hoy,
                        Cuota.deleted_at.is_(None),
                    )
                )
            ).scalar_one()
            or 0
        )
        cfg = (
            await session.execute(
                select(CarteraConfig).where(
                    CarteraConfig.tenant_id == tid, CarteraConfig.cartera_id == cartera.id
                )
            )
        ).scalar_one_or_none()
        comision_pct = cfg.comision_porcentaje if cfg is not None else Decimal(0)
        comision = (cobrado * comision_pct / Decimal(100)).quantize(Decimal("1"))
        caja = await _caja_de(session, tid, cartera.id)
        clientes = (
            (
                await session.execute(
                    select(Cliente).where(
                        Cliente.tenant_id == tid,
                        Cliente.cartera_id == cartera.id,
                        Cliente.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        vigentes = (
            (
                await session.execute(
                    select(Prestamo.cliente_id).where(
                        Prestamo.tenant_id == tid,
                        Prestamo.cartera_id == cartera.id,
                        Prestamo.estatus == "vigente",
                        Prestamo.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        con_prestamo = set(vigentes)
        visitas = (
            await session.execute(
                select(Visita.cliente_id, Visita.resultado).where(
                    Visita.tenant_id == tid,
                    Visita.cartera_id == cartera.id,
                    Visita.fecha >= hoy_dt.date(),
                    Visita.created_at >= hoy_dt,
                    Visita.deleted_at.is_(None),
                )
            )
        ).all()
        pagaron = {v.cliente_id for v in visitas if v.resultado == "pago"}
        pagos_hoy = (
            (
                await session.execute(
                    select(Pago.fecha_hora)
                    .where(
                        Pago.tenant_id == tid,
                        Pago.prestamo_id.in_(prestamo_ids),
                        Pago.fecha_hora >= hoy_dt,
                        Pago.deleted_at.is_(None),
                    )
                    .order_by(Pago.fecha_hora)
                )
            )
            .scalars()
            .all()
        )
        horas = [a_local(pg, zona).strftime("%H:%M") for pg in pagos_hoy if pg is not None]
        detalle = {
            "pagaron": len(pagaron),
            "faltan": max(len(con_prestamo - pagaron), 0),
            "totalDia": len(con_prestamo),
            "sinCuentas": max(len(clientes) - len(con_prestamo), 0),
            "horaPrimera": horas[0] if horas else None,
            "horaUltima": horas[-1] if horas else None,
        }
        liquidacion = Liquidacion(
            tenant_id=tid,
            cartera_id=cartera.id,
            fecha=hoy,
            periodo=periodo,
            caja_anterior=caja.saldo_inicial,
            caja_actual=caja.saldo_actual,
            total_cobrado=cobrado,
            total_prestado=prestado,
            total_gastos=gastos,
            comision_porcentaje=comision_pct,
            comision_valor=comision,
            estimado_acobrar=estimado,
            total_inyeccion=inyeccion,
            suma_cartera=suma_cartera,
            detalle=detalle,
        )
        session.add(liquidacion)
        await session.flush()
        return Liquidation(
            cartera=cartera.nombre,
            fecha=liquidacion.fecha,
            periodo=liquidacion.periodo,
            cobrado=float(liquidacion.total_cobrado or 0),
            gastos=float(liquidacion.total_gastos or 0),
            comision=float(liquidacion.comision_valor or 0),
        )


class ExpenseApproval(BaseModel):
    """Sin cuerpo: la aprobación no lleva datos extra (paridad con el clásico)."""


@router.post("/expenses/{expense_id}/approve", status_code=204)
async def approve_expense(
    expense_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Response:
    """Aprueba el gasto: descuenta su valor de la caja de la cartera (una sola vez)."""
    tid = principal.tenant_id
    async with get_session() as session:
        gasto = await _get_active(session, Gasto, expense_id, tid)
        if gasto is None:
            raise ApiError.not_found("Gasto no encontrado.")
        if gasto.aprobado:
            return Response(status_code=204)
        gasto.aprobado = True
        caja = await _caja_de(session, tid, gasto.cartera_id)
        caja.saldo_actual = (caja.saldo_actual or Decimal(0)) - (gasto.valor or Decimal(0))
        _audit(
            session,
            tid,
            "gasto",
            gasto.id,
            "editar",
            antes={"aprobado": False},
            despues={"aprobado": True},
            motivo="Gasto aprobado",
        )
    return Response(status_code=204)


class ExpenseIn(BaseModel):
    descripcion: str
    valor: float


class ExpenseCreate(ExpenseIn):
    cartera_id: uuid.UUID


def _as_expense(row: Gasto) -> Expense:
    return Expense(
        id=row.id,
        fecha=row.fecha_hora.strftime("%Y-%m-%d") if row.fecha_hora else "",
        descripcion=row.descripcion,
        valor=float(row.valor or 0),
        aprobado=bool(row.aprobado),
    )


def _expense_values(payload: ExpenseIn) -> dict[str, Any]:
    descripcion = payload.descripcion.strip()
    if not descripcion:
        raise ApiError.bad_request("La descripción es obligatoria.", "missing_description")
    if payload.valor <= 0:
        raise ApiError.bad_request("El valor del gasto debe ser mayor a cero.", "invalid_amount")
    return {"descripcion": descripcion, "valor": Decimal(str(payload.valor))}


@router.post("/expenses", response_model=Expense, status_code=201)
async def create_expense(
    payload: ExpenseCreate,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Expense:
    """Registra un gasto de la cartera (nace sin aprobar: no toca la caja hasta aprobarse)."""
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, payload.cartera_id, tid)
        if cartera is None:
            raise ApiError.bad_request("La cartera indicada no existe.", "invalid_portfolio")
        values = _expense_values(payload)
        gasto = Gasto(
            tenant_id=tid,
            cartera_id=cartera.id,
            descripcion=values["descripcion"],
            valor=values["valor"],
            aprobado=False,
        )
        session.add(gasto)
        await session.flush()
        return _as_expense(gasto)


@router.put("/expenses/{expense_id}", response_model=Expense)
async def update_expense(
    expense_id: uuid.UUID,
    payload: ExpenseIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Expense:
    """Edita un gasto SIN aprobar.

    El clásico permite editar también los aprobados, pero eso descuadra la caja
    (el valor descontado no se ajusta): aquí se bloquea a propósito.
    """
    tid = principal.tenant_id
    async with get_session() as session:
        gasto = await _get_active(session, Gasto, expense_id, tid)
        if gasto is None:
            raise ApiError.not_found("Gasto no encontrado.")
        if gasto.aprobado:
            raise ApiError.bad_request(
                "El gasto ya está aprobado: no se puede editar (descuadraría la caja).",
                "expense_approved",
            )
        values = _expense_values(payload)
        gasto.descripcion = values["descripcion"]
        gasto.valor = values["valor"]
        return _as_expense(gasto)


# ------------------------------- configuración de cartera y notas (3.5)
# (nombre, tipo) — espejo de _CONFIG_FIELDS del panel clásico.
CARTERA_CONFIG_FIELDS: list[tuple[str, str]] = [
    ("cuotas_minimas_prestamo", "int"),
    ("cuotas_atraso_umbral", "int"),
    ("manejo_cupo_activo", "bool"),
    ("cupo_default", "num"),
    ("recargo_activo", "bool"),
    ("bloquear_cambio_interes", "bool"),
    ("comision_activa", "bool"),
    ("comision_porcentaje", "num"),
    ("mostrar_fecha_ultima_liquidada", "bool"),
    ("mostrar_caja", "bool"),
    ("mostrar_cobrado_liquidada", "bool"),
    ("mostrar_prestamos", "bool"),
    ("mostrar_cobro_estimado", "bool"),
    ("ocultar_cartera", "bool"),
    ("eliminar_prestamos_apk", "bool"),
    ("eliminar_pagos_apk", "bool"),
    ("eliminar_abonos_apk", "bool"),
    ("eliminar_gastos_apk", "bool"),
    ("eliminar_inyeccion_apk", "bool"),
    ("registrar_inyeccion_apk", "bool"),
    ("generar_reportes_apk", "bool"),
    ("reconocimiento_facial_activo", "bool"),
    ("registro_documento_cliente", "bool"),
    ("bloqueo_automatico_clientes", "bool"),
    ("borrar_clientes_sin_deuda", "bool"),
    # Campos del clásico que faltaban en la API: sin esto el panel nuevo no podía
    # leerlos ni guardarlos (el guardado los dejaba intactos, pero eran invisibles).
    ("permitir_cambio_fecha_prestamo", "bool"),
    ("dias_no_laborables", "text"),
    ("periodo_liquidacion", "text"),
    ("dias_anticipacion_notificacion", "int"),
    ("aviso_dia_cobro", "bool"),
    ("umbral_mora_notificacion", "int"),
    ("ruta_habilitada", "bool"),
    ("radio_zona_m", "int"),
]


class PortfolioConfig(BaseModel):
    values: dict[str, Any]


def _config_values(cfg: CarteraConfig | None) -> dict[str, Any]:
    """Sin configuración guardada, los valores por defecto del modelo: son los que aplican y los que el panel reenvía."""
    values: dict[str, Any] = {}
    for nombre, tipo in CARTERA_CONFIG_FIELDS:
        actual = getattr(cfg, nombre, None) if cfg is not None else CarteraConfig.__table__.c[nombre].default.arg
        if tipo == "bool":
            values[nombre] = bool(actual) if actual is not None else False
        elif nombre == "radio_zona_m":
            values[nombre] = radio_valido(actual)
        elif tipo == "int":
            values[nombre] = int(actual) if actual is not None else 0
        elif tipo == "text":
            values[nombre] = str(actual) if actual is not None else ""
        else:
            values[nombre] = float(actual) if actual is not None else 0.0
    return values


@router.get("/portfolios/{cartera_id}/config", response_model=PortfolioConfig)
async def get_portfolio_config(
    cartera_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras"))],
) -> PortfolioConfig:
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        cfg = (
            await session.execute(
                select(CarteraConfig).where(
                    CarteraConfig.tenant_id == tid, CarteraConfig.cartera_id == cartera.id
                )
            )
        ).scalar_one_or_none()
        return PortfolioConfig(values=_config_values(cfg))


@router.put("/portfolios/{cartera_id}/config", response_model=PortfolioConfig)
async def save_portfolio_config(
    cartera_id: uuid.UUID,
    payload: PortfolioConfig,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> PortfolioConfig:
    """Guarda la configuración de la cartera (misma coerción de tipos que el clásico)."""
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        cfg = (
            await session.execute(
                select(CarteraConfig).where(
                    CarteraConfig.tenant_id == tid, CarteraConfig.cartera_id == cartera.id
                )
            )
        ).scalar_one_or_none()
        if cfg is None:
            cfg = CarteraConfig(tenant_id=tid, cartera_id=cartera.id)
            session.add(cfg)
        for nombre, tipo in CARTERA_CONFIG_FIELDS:
            if nombre not in payload.values:
                continue
            bruto = payload.values[nombre]
            if tipo == "bool":
                setattr(cfg, nombre, bool(bruto))
            elif tipo == "text":
                setattr(cfg, nombre, str(bruto or ""))
            elif nombre == "radio_zona_m":
                setattr(cfg, nombre, radio_valido(bruto))
            elif tipo == "int":
                try:
                    setattr(cfg, nombre, int(bruto or 0))
                except (TypeError, ValueError):
                    continue
            else:
                try:
                    setattr(cfg, nombre, Decimal(str(bruto or 0)))
                except Exception:
                    continue
        await session.flush()
        return PortfolioConfig(values=_config_values(cfg))


class CheckInRow(BaseModel):
    id: uuid.UUID
    fecha: str
    cliente_id: uuid.UUID
    cliente: str
    resultado: str
    zona_estado: str | None
    distancia_m: float | None
    precision_m: float | None
    capturado_en: str | None


class CheckIns(BaseModel):
    radio_m: int
    fuera_de_zona: int
    sin_posicion: int
    total: int
    items: list[CheckInRow]


@router.get("/portfolios/{cartera_id}/checkins", response_model=CheckIns)
async def list_checkins(
    cartera_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras"))],
    solo_fuera_de_zona: bool = False,
    limit: int = 100,
) -> CheckIns:
    """Dónde estaba el gestor al registrar cada visita (HU-COB-03). Solo las coordenadas del
    cliente cuentan como dato de negocio: aquí no se devuelven las del gestor."""
    tid = principal.tenant_id
    limit = max(1, min(limit, 500))
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        cfg = (await session.execute(select(CarteraConfig).where(CarteraConfig.tenant_id == tid, CarteraConfig.cartera_id == cartera.id))).scalar_one_or_none()
        base = [Visita.tenant_id == tid, Visita.cartera_id == cartera.id, Visita.deleted_at.is_(None), Visita.created_at >= datetime.now(UTC) - timedelta(days=30)]
        conteo = dict(
            (await session.execute(select(Visita.zona_estado, func.count()).where(*base).group_by(Visita.zona_estado))).all()
        )
        filtro = [*base, Visita.zona_estado == "fuera_de_zona"] if solo_fuera_de_zona else base
        filas = (
            await session.execute(
                select(Visita, Cliente.nombre).join(Cliente, and_(Cliente.id == Visita.cliente_id, Cliente.tenant_id == tid)).where(*filtro).order_by(Visita.created_at.desc()).limit(limit)
            )
        ).all()
        items = [
            CheckInRow(
                id=v.id,
                fecha=v.fecha.isoformat(),
                cliente_id=v.cliente_id,
                cliente=nombre or "",
                resultado=v.resultado,
                zona_estado=v.zona_estado,
                distancia_m=v.distancia_m,
                precision_m=v.precision_m,
                capturado_en=v.capturado_en.isoformat() if v.capturado_en else None,
            )
            for v, nombre in filas
        ]
        return CheckIns(
            radio_m=radio_valido(cfg.radio_zona_m if cfg else None),
            fuera_de_zona=int(conteo.get("fuera_de_zona", 0)),
            sin_posicion=int(conteo.get("sin_posicion", 0)) + int(conteo.get(None, 0)),
            total=sum(int(n) for n in conteo.values()),
            items=items,
        )


class NoteIn(BaseModel):
    nota: str


class NoteRow(BaseModel):
    id: uuid.UUID
    nota: str
    fecha: str
    autor: str


def _as_note(row: CarteraNota) -> NoteRow:
    return NoteRow(
        id=row.id,
        nota=row.nota,
        fecha=row.created_at.isoformat() if row.created_at else "",
        autor=row.creado_por_rol or "",
    )


@router.get("/portfolios/{cartera_id}/notes", response_model=list[NoteRow])
async def list_notes(
    cartera_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras"))],
) -> list[NoteRow]:
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        notas = (
            (
                await session.execute(
                    select(CarteraNota)
                    .where(
                        CarteraNota.tenant_id == tid,
                        CarteraNota.cartera_id == cartera.id,
                        CarteraNota.deleted_at.is_(None),
                    )
                    .order_by(CarteraNota.created_at.desc())
                    .limit(100)
                )
            )
            .scalars()
            .all()
        )
    return [_as_note(n) for n in notas]


@router.post("/portfolios/{cartera_id}/notes", response_model=NoteRow, status_code=201)
async def create_note(
    cartera_id: uuid.UUID,
    payload: NoteIn,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> NoteRow:
    nota = payload.nota.strip()
    if not nota:
        raise ApiError.bad_request("La nota no puede estar vacía.", "missing_note")
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        row = CarteraNota(
            tenant_id=tid, cartera_id=cartera.id, nota=nota, creado_por_rol="admin"
        )
        session.add(row)
        await session.flush()
        return _as_note(row)


@router.delete("/notes/{note_id}", status_code=204)
async def delete_note(
    note_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> Response:
    tid = principal.tenant_id
    async with get_session() as session:
        nota = await _get_active(session, CarteraNota, note_id, tid)
        if nota is None:
            raise ApiError.not_found("Nota no encontrada.")
        nota.deleted_at = datetime.now(UTC)
    return Response(status_code=204)


# ------------------------------------------------ alta de dispositivos (3.5)
class DeviceCreate(BaseModel):
    gestor_id: uuid.UUID | None = None
    cartera_id: uuid.UUID | None = None
    imei: str = ""
    whatsapp: str = ""


class DeviceCreated(BaseModel):
    codigo: str
    api_key: str
    gestor: str | None = None


@router.post("/devices", response_model=DeviceCreated, status_code=201)
async def create_device(
    payload: DeviceCreate,
    principal: Annotated[Principal, Depends(require("pack_cobranza:dispositivos", write=True))],
) -> DeviceCreated:
    """Genera un dispositivo para la app de campo.

    El `codigo` y la `api_key` se devuelven **una sola vez**: en la base solo queda
    el hash de la API key (paridad con el clásico, ADR-0057).
    """
    tid = principal.tenant_id
    async with get_session() as session:
        gestor = None
        if payload.gestor_id is not None:
            gestor = await _get_active(session, Gestor, payload.gestor_id, tid)
            if gestor is None:
                raise ApiError.bad_request("El gestor indicado no existe.", "invalid_collector")
        if payload.cartera_id is not None and await _get_active(
            session, Cartera, payload.cartera_id, tid
        ) is None:
            raise ApiError.bad_request("La cartera indicada no existe.", "invalid_portfolio")
        codigo = str(uuid.uuid4())
        api_key = secrets.token_urlsafe(32)
        session.add(
            Device(
                tenant_id=tid,
                codigo=codigo,
                api_key_hash=hash_password(api_key),
                gestor_id=gestor.id if gestor is not None else None,
                cartera_id=payload.cartera_id,
                imei=(payload.imei or "").strip() or None,
                whatsapp_number=(payload.whatsapp or "").strip() or None,
            )
        )
        return DeviceCreated(
            codigo=codigo,
            api_key=api_key,
            gestor=f"{gestor.nombre} {gestor.apellido or ''}".strip() if gestor else None,
        )


# ------------------------------------------- permisos del gestor (3.5)
class CollectorPermissions(BaseModel):
    catalogo: list[str]
    activos: list[str]


async def _permisos_de(session: Any, tid: uuid.UUID, gestor_id: uuid.UUID) -> list[str]:
    rows = (
        (
            await session.execute(
                select(GestorPermiso).where(
                    GestorPermiso.tenant_id == tid, GestorPermiso.gestor_id == gestor_id
                )
            )
        )
        .scalars()
        .all()
    )
    return [row.permiso for row in rows if row.habilitado]


@router.get("/collectors/{collector_id}/permissions", response_model=CollectorPermissions)
async def get_collector_permissions(
    collector_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:gestores"))],
) -> CollectorPermissions:
    tid = principal.tenant_id
    async with get_session() as session:
        gestor = await _get_active(session, Gestor, collector_id, tid)
        if gestor is None:
            raise ApiError.not_found("Gestor no encontrado.")
        activos = await _permisos_de(session, tid, gestor.id)
    return CollectorPermissions(catalogo=list(GESTOR_PERMISOS), activos=activos)


class CollectorPermissionsUpdate(BaseModel):
    permisos: list[str]


@router.put("/collectors/{collector_id}/permissions", response_model=CollectorPermissions)
async def save_collector_permissions(
    collector_id: uuid.UUID,
    payload: CollectorPermissionsUpdate,
    principal: Annotated[Principal, Depends(require("pack_cobranza:gestores", write=True))],
) -> CollectorPermissions:
    """Marca/desmarca la matriz del gestor (17 permisos; los desconocidos se ignoran)."""
    marcados = {p for p in payload.permisos if p in GESTOR_PERMISOS}
    tid = principal.tenant_id
    async with get_session() as session:
        gestor = await _get_active(session, Gestor, collector_id, tid)
        if gestor is None:
            raise ApiError.not_found("Gestor no encontrado.")
        existentes = (
            (
                await session.execute(
                    select(GestorPermiso).where(
                        GestorPermiso.tenant_id == tid, GestorPermiso.gestor_id == gestor.id
                    )
                )
            )
            .scalars()
            .all()
        )
        por_permiso = {row.permiso: row for row in existentes}
        for permiso in GESTOR_PERMISOS:
            row = por_permiso.get(permiso)
            if row is None:
                session.add(
                    GestorPermiso(
                        tenant_id=tid,
                        gestor_id=gestor.id,
                        permiso=permiso,
                        habilitado=permiso in marcados,
                    )
                )
            else:
                row.habilitado = permiso in marcados
        await session.flush()
        activos = await _permisos_de(session, tid, gestor.id)
    return CollectorPermissions(catalogo=list(GESTOR_PERMISOS), activos=activos)


# --------------------------------------------- trayectoria del día (3.5)
class RouteClient(BaseModel):
    id: uuid.UUID
    cliente: str
    telefono: str
    saldo: float
    mora: int
    riesgo: str
    lat: float | None
    lng: float | None


class RoutePlan(BaseModel):
    orden: list[uuid.UUID]
    distancia_km: float
    tiempo_min: int
    fecha: str
    # Clientes del día sin coordenadas: quedan fuera del plan (HU-COB-01).
    sin_ubicar: list[uuid.UUID] = []
    # Trayectos de hasta 9 paradas agrupadas por cercanía (HU-COB-04); `orden` es su concatenación.
    trayectos: list[list[uuid.UUID]] = []


class RoutePoint(BaseModel):
    lat: float
    lng: float


class RouteReal(BaseModel):
    """Recorrido real del gestor contra el plan (HU-COB-04)."""

    fecha: str
    km: float
    puntos: list[RoutePoint]


class CollectorLive(BaseModel):
    """Gestor en campo (HU-COB-11): su última posición de hoy y el estado que se deduce de ella."""

    gestor_id: uuid.UUID
    nombre: str
    cartera_id: uuid.UUID | None = None
    cartera_nombre: str | None = None
    lat: float | None = None
    lng: float | None = None
    reportado_en: datetime | None = None
    estado: Literal["en_linea", "sin_senal", "sin_jornada"]


class RouteOut(BaseModel):
    clientes: list[RouteClient]
    plan: RoutePlan | None
    real: RouteReal | None = None
    # Gestor de la cartera con la jornada abierta (HU-COB-11); `None` si no salió o ya cerró.
    gestor: CollectorLive | None = None


async def _reloj(tid: uuid.UUID | None) -> tuple[datetime, date, Any]:
    """Ahora en UTC, hoy del negocio y su zona (ADR-0202), leídos una vez por petición."""
    zona = await zona_del_negocio(tid)
    ahora = datetime.now(UTC)
    return ahora, ahora.astimezone(zona).date(), zona


def _en_vivo(g: en_campo.GestorEnCampo) -> CollectorLive:
    return CollectorLive(
        gestor_id=g.gestor_id,
        nombre=g.nombre,
        cartera_id=g.cartera_id,
        cartera_nombre=g.cartera_nombre,
        lat=g.lat,
        lng=g.lng,
        reportado_en=g.reportado_en,
        estado=g.estado,
    )


async def _clientes_del_dia(
    session: Any, tid: uuid.UUID, cartera_id: uuid.UUID
) -> list[RouteClient]:
    """Clientes a visitar: préstamo vigente con cuotas pendientes o atrasadas (rutas.py, HU-COB-04)."""
    return [
        RouteClient(
            id=uuid.UUID(c["id"]),
            cliente=c["cliente"],
            telefono=c["telefono"],
            saldo=c["saldo"],
            mora=c["mora"],
            riesgo=c["riesgo"] or "blanco",
            lat=float(c["lat"]) if c["lat"] is not None else None,
            lng=float(c["lng"]) if c["lng"] is not None else None,
        )
        for c in await rutas.clientes_para_ruta(session, tid, cartera_id)
    ]


async def _ultimo_plan(session: Any, tid: uuid.UUID, cartera_id: uuid.UUID) -> RoutePlan | None:
    row = (
        await session.execute(
            select(CarteraOptimizadaLog)
            .where(
                CarteraOptimizadaLog.tenant_id == tid,
                CarteraOptimizadaLog.cartera_id == cartera_id,
                CarteraOptimizadaLog.tipo == "planificada",
            )
            .order_by(CarteraOptimizadaLog.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    return RoutePlan(
        orden=[uuid.UUID(str(c)) for c in (row.orden_clientes or [])],
        distancia_km=float(row.distancia_estimada_km or 0),
        tiempo_min=int(row.tiempo_estimado_min or 0),
        fecha=row.fecha.isoformat(),
        trayectos=[[uuid.UUID(i) for i in t] for t in rutas.trayectos_de(row)],
    )


async def _recorrido_real(
    session: Any, tid: uuid.UUID, cartera_id: uuid.UUID, desde: datetime, hoy: date
) -> RouteReal | None:
    """Recorrido de hoy (día del negocio): las posiciones si son más nuevas que la última
    trayectoria enviada (jornada abierta o reabierta); si no, esa trayectoria (HU-COB-04/11)."""
    row = (
        await session.execute(
            select(CarteraOptimizadaLog)
            .where(
                CarteraOptimizadaLog.tenant_id == tid,
                CarteraOptimizadaLog.cartera_id == cartera_id,
                CarteraOptimizadaLog.tipo == "real",
                CarteraOptimizadaLog.created_at >= desde,
            )
            .order_by(CarteraOptimizadaLog.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    posiciones = await en_campo.posiciones_de_hoy(session, tid, cartera_id, desde)
    if posiciones and (row is None or posiciones[-1][0] > row.created_at):
        puntos = [(lat, lng) for _, lat, lng in posiciones]
    elif row is not None:
        puntos = [
            (float(p["latitud"]), float(p["longitud"]))
            for p in (row.orden_clientes or [])
            if isinstance(p, dict) and p.get("latitud") is not None and p.get("longitud") is not None
        ]
    else:
        return None
    if len(puntos) < 2:
        return None
    return RouteReal(
        fecha=hoy.isoformat(),
        km=round(rutas.km_de_recorrido(puntos), 2),
        puntos=[RoutePoint(lat=lat, lng=lng) for lat, lng in en_campo.reducir(puntos)],
    )


@router.get("/portfolios/{cartera_id}/route", response_model=RouteOut)
async def get_route(
    cartera_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras"))],
) -> RouteOut:
    """Clientes del día (mora desc), el último plan con sus trayectos, el recorrido de hoy y el gestor en campo."""
    tid = principal.tenant_id
    ahora, hoy, zona = await _reloj(tid)
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        clientes = await _clientes_del_dia(session, tid, cartera.id)
        plan = await _ultimo_plan(session, tid, cartera.id)
        real = await _recorrido_real(session, tid, cartera.id, en_campo.inicio_del_dia_utc(hoy, zona), hoy)
        equipo = await en_campo.gestores_en_campo(session, tid, ahora, hoy, zona)
    gestor = next((g for g in equipo if g.cartera_id == cartera.id and g.estado != "sin_jornada"), None)
    return RouteOut(clientes=clientes, plan=plan, real=real, gestor=_en_vivo(gestor) if gestor else None)


@router.get("/collectors/live", response_model=list[CollectorLive])
async def collectors_live(
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras"))],
) -> list[CollectorLive]:
    """Gestores activos con su última posición de hoy y su estado (HU-COB-11). Lo sondea el panel."""
    tid = principal.tenant_id
    ahora, hoy, zona = await _reloj(tid)
    async with get_session() as session:
        equipo = await en_campo.gestores_en_campo(session, tid, ahora, hoy, zona)
    return [_en_vivo(g) for g in equipo]


@router.post("/portfolios/{cartera_id}/route/optimize", response_model=RoutePlan, status_code=201)
async def optimize_route(
    cartera_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_cobranza:carteras", write=True))],
) -> RoutePlan:
    """Optimiza la ruta (trayectos por cercanía, módulo `rutas`), guarda el plan y lo audita."""
    tid = principal.tenant_id
    async with get_session() as session:
        cartera = await _get_active(session, Cartera, cartera_id, tid)
        if cartera is None:
            raise ApiError.not_found("Cartera no encontrada.")
        plan, _clientes, sin_ubicar = await rutas.planificar_cartera(session, tid, cartera.id)
        hoy = date.today()
        sin = [uuid.UUID(i) for i in sin_ubicar]
        if not plan.orden:
            # Sin ubicación no es un error: se devuelve el plan vacío y la lista de pendientes.
            return RoutePlan(orden=[], distancia_km=0.0, tiempo_min=0, fecha=hoy.isoformat(), sin_ubicar=sin)
        rutas.guardar_plan(session, tid, cartera.id, plan)
        _audit(
            session,
            tid,
            "trayecto",
            cartera.id,
            "crear",
            despues={"clientes": len(plan.orden), "trayectos": len(plan.trayectos), "km": plan.km},
        )
        return RoutePlan(
            orden=[uuid.UUID(i) for i in plan.orden],
            distancia_km=plan.km,
            tiempo_min=plan.minutos,
            fecha=hoy.isoformat(),
            sin_ubicar=sin,
            trayectos=[[uuid.UUID(i) for i in t.ids] for t in plan.trayectos],
        )


# ------------------------------------- cambios de cliente (cierre 3.5)
class ClientChange(BaseModel):
    id: uuid.UUID
    campos_propuestos: dict[str, Any]
    estado: str
    solicitado_por: str
    fecha: str
    motivo_rechazo: str | None = None


def _as_change(row: CambioCliente) -> ClientChange:
    return ClientChange(
        id=row.id,
        campos_propuestos=row.campos_propuestos or {},
        estado=row.estado,
        solicitado_por=row.solicitado_por_rol or "",
        fecha=row.created_at.isoformat() if row.created_at else "",
        motivo_rechazo=row.motivo_rechazo,
    )


class ClientChangeDecision(BaseModel):
    decision: str
    motivo: str = ""


CHANGE_FIELDS = (
    "nombre",
    "apellido",
    "negocio",
    "telefono_whatsapp",
    "tipo_documento",
    "numero_documento",
)


@router.get("/client-changes", response_model=list[ClientChange])
async def list_client_changes(
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes"))],
    cliente_id: uuid.UUID | None = None,
    estado: str = "pendiente",
) -> list[ClientChange]:
    tid = principal.tenant_id
    query = select(CambioCliente).where(CambioCliente.tenant_id == tid)
    if cliente_id is not None:
        query = query.where(CambioCliente.cliente_id == cliente_id)
    if estado:
        query = query.where(CambioCliente.estado == estado)
    async with get_session() as session:
        rows = (
            (await session.execute(query.order_by(CambioCliente.created_at.desc()).limit(200)))
            .scalars()
            .all()
        )
    return [_as_change(r) for r in rows]


@router.post("/client-changes/{change_id}/decision", response_model=ClientChange)
async def decide_client_change(
    change_id: uuid.UUID,
    payload: ClientChangeDecision,
    principal: Annotated[Principal, Depends(require("pack_cobranza:clientes", write=True))],
) -> ClientChange:
    """Aprueba (aplica los campos propuestos al cliente) o rechaza (con motivo)."""
    if payload.decision not in ("aprobar", "rechazar"):
        raise ApiError.bad_request("Decisión inválida: usa 'aprobar' o 'rechazar'.", "invalid_decision")
    tid = principal.tenant_id
    async with get_session() as session:
        cambio = (
            await session.execute(
                select(CambioCliente).where(
                    CambioCliente.id == change_id, CambioCliente.tenant_id == tid
                )
            )
        ).scalar_one_or_none()
        if cambio is None:
            raise ApiError.not_found("Cambio no encontrado.")
        if cambio.estado != "pendiente":
            raise ApiError.bad_request("El cambio ya fue revisado.", "already_reviewed")
        aplicados: dict[str, Any] = {}
        if payload.decision == "aprobar":
            cliente = await _get_active(session, Cliente, cambio.cliente_id, tid)
            if cliente is None:
                raise ApiError.not_found("Cliente no encontrado.")
            for campo, valor in (cambio.campos_propuestos or {}).items():
                if campo in CHANGE_FIELDS and valor is not None:
                    setattr(cliente, campo, str(valor))
                    aplicados[campo] = str(valor)
            cambio.estado = "aprobado"
        else:
            cambio.estado = "rechazado"
            cambio.motivo_rechazo = payload.motivo.strip() or None
        cambio.revisado_por = principal.admin.id
        cambio.revisado_en = datetime.now(UTC)
        _audit(
            session,
            tid,
            "cambio_cliente",
            cambio.id,
            "editar",
            antes={"estado": "pendiente"},
            despues={"estado": cambio.estado, **aplicados},
            motivo=cambio.motivo_rechazo,
        )
        return _as_change(cambio)


class GestorTokenRequest(BaseModel):
    """Credenciales de dispositivo opcionales para el enforcement (ADR-0068)."""

    imei: str | None = None
    whatsapp: str | None = None


@router.post("/gestor-token")
async def gestor_token(
    payload: GestorTokenRequest,
    request: Request,
    principal: Annotated[Principal, Depends(get_principal)],
) -> JSONResponse:
    """Sesión admin → par de tokens de campo del negocio activo (HU-APP-02, ADR-0098).

    Reusa la lógica del login unificado de la API de campo (ADR-0081): resuelve
    la membresía de campo del admin en el negocio activo (`X-Tenant-Id`) y emite
    access/refresh con el enforcement de vinculación de dispositivo. El core no
    conoce a los usuarios de campo; este endpoint vive en el pack.
    """
    from .api_gestor import _membresias_de_campo, _sesion_de_membresia

    if principal.tenant_id is None:
        raise ApiError(400, "sin_negocio", "Selecciona un negocio (X-Tenant-Id).")
    membresias = await _membresias_de_campo(principal.admin, solo=principal.tenant_id)
    if not membresias:
        raise ApiError(403, "sin_acceso_campo", "Sin acceso de campo en este negocio.")
    return await _sesion_de_membresia(
        request,
        principal.admin,
        membresias[0],
        payload.imei or "",
        payload.whatsapp or "",
    )
