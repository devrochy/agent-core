"""Lo que ve el owner del programa de referidos: su código y sus referidos (HU-REF-10, SPEC-55, ADR-0214 §9).

Todo bajo el `tenant_scope` del negocio del owner: la RLS forzada de `referral_codes` y `referrals` aplica a cada
lectura y escritura, sin funciones `SECURITY DEFINER`.

- `obtener_o_crear_codigo`: el código activo del negocio; si no tiene, lo crea. Idempotente por el único parcial
  `uq_referral_codes_activo (tenant_id) WHERE estado = 'activo'`: dos peticiones simultáneas terminan con el mismo código.
- `regenerar_codigo`: retira el activo y crea otro, con candado por negocio y `Idempotency-Key` (Redis, 24 h). Las
  atribuciones vigentes siguen valiendo: guardan el `referidor_tenant_id`, no el código (ADR-0214 §5).
- `listar_referidos`: página por `(created_at, id)` descendente, con filtro por estado y un resumen del programa del
  negocio. Una sola consulta de página y una de resumen: sin N+1 (el plan sale de un catálogo en memoria).

Lo que NUNCA sale de aquí: `referido_tenant_id`, `motivo_codigo` (interno), `alta_referencia`, `pago_id`, `via`,
huellas ni datos personales del referido (ADR-0214 §9). El `motivo_publico` es genérico y no dice qué señal saltó.
"""

from __future__ import annotations

import base64
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError

from core.billing.plans import PLANS_BY_ID
from core.config import get_settings
from core.db.models import Referral, ReferralCode
from core.db.session import get_session
from core.memory.working import get_redis
from core.provisioning.vendedores import primer_vendedor
from core.referrals import programa
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope

log = get_logger(__name__)

# 31 símbolos, sin 0 O 1 I L (mismo alfabeto que el CHECK de la migración 0164): 31^8 ≈ 2^39,6.
ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
LARGO = 8
_INTENTOS_CODIGO = 5
_UQ_ACTIVO = "uq_referral_codes_activo"
_UQ_CODIGO = "uq_referral_codes_codigo"

ESTADOS = ("atribuido", "en_espera", "otorgado", "anulado", "rechazado")
# Siguen dentro del programa: no están anulados ni rechazados (el resumen los cuenta como «activos»).
_ACTIVOS = ("atribuido", "en_espera", "otorgado")

_CLAVE = re.compile(r"[A-Za-z0-9_.:-]{8,128}")
_TTL_IDEMPOTENCIA = 24 * 60 * 60


class ErrorReferidos(Exception):
    """Error de dominio con status y código estables; el router lo traduce a `ApiError`."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def generar_codigo() -> str:
    """8 caracteres aleatorios (CSPRNG) del alfabeto sin ambiguos; nunca derivado del slug ni del negocio."""
    return "".join(secrets.choice(ALFABETO) for _ in range(LARGO))


def enlace(codigo: str) -> str:
    base = get_settings().landing_base_url.strip().rstrip("/")
    return f"{base}/?ref={codigo}"


def validar_clave(clave: str | None) -> str:
    valor = (clave or "").strip()
    if not valor:
        raise ErrorReferidos(400, "idempotency_key_requerida", "Falta la cabecera Idempotency-Key.")
    if not _CLAVE.fullmatch(valor):
        raise ErrorReferidos(
            400, "idempotency_key_invalida", "La Idempotency-Key debe tener de 8 a 128 caracteres sin espacios."
        )
    return valor


# --------------------------------------------------------------------------- código
async def _activo(session: Any, tenant_id: uuid.UUID) -> ReferralCode | None:
    return (
        await session.execute(
            select(ReferralCode).where(ReferralCode.tenant_id == tenant_id, ReferralCode.estado == "activo")
        )
    ).scalar_one_or_none()


async def _insertar(session: Any, tenant_id: uuid.UUID) -> ReferralCode | None:
    """Crea un código activo. `None` si otro proceso creó el activo del negocio en el mismo instante.

    Un choque del código global (≈ 2^-40 por intento) se reintenta con otro código; el del único parcial no: el
    negocio ya tiene su código y el llamador lo lee.
    """
    for _ in range(_INTENTOS_CODIGO):
        fila = ReferralCode(tenant_id=tenant_id, codigo=generar_codigo(), estado="activo")
        try:
            async with session.begin_nested():
                session.add(fila)
                await session.flush()
        except IntegrityError as exc:
            if _UQ_ACTIVO in str(exc.orig):
                return None
            if _UQ_CODIGO in str(exc.orig):
                continue
            raise
        return fila
    raise ErrorReferidos(503, "codigo_no_disponible", "No se pudo generar un código. Inténtalo de nuevo.")


async def obtener_o_crear_codigo(tenant_id: uuid.UUID) -> str:
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            actual = await _activo(session, tenant_id)
            if actual is None:
                actual = await _insertar(session, tenant_id) or await _activo(session, tenant_id)
            if actual is None:  # pragma: no cover - el único parcial garantiza que existe
                raise ErrorReferidos(503, "codigo_no_disponible", "No se pudo obtener el código.")
            return actual.codigo


def _clave_redis(tenant_id: uuid.UUID, clave: str) -> str:
    return f"referidos:regenerar:{tenant_id}:{clave}"


async def regenerar_codigo(tenant_id: uuid.UUID, idempotency_key: str | None) -> tuple[str, bool]:
    """Retira el código activo y crea otro. Devuelve `(código, repetido)`.

    Con la misma `Idempotency-Key` devuelve el mismo código nuevo y no rota otra vez. El candado consultivo por negocio
    serializa dos peticiones con la misma clave (la segunda ve la clave ya escrita). Redis falla cerrado: sin él no se
    puede garantizar la idempotencia y es preferible no rotar a rotar dos veces.
    """
    clave = validar_clave(idempotency_key)
    redis = get_redis()
    llave = _clave_redis(tenant_id, clave)
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            await session.execute(
                text("select pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": f"referidos:codigo:{tenant_id}"},
            )
            try:
                previo = await redis.get(llave)
            except Exception as exc:
                log.warning("referral_regenerar_redis_caido", tenant_id=str(tenant_id))
                raise ErrorReferidos(503, "idempotencia_no_disponible", "Inténtalo de nuevo en un momento.") from exc
            if previo:
                try:
                    codigo_id = uuid.UUID(previo if isinstance(previo, str) else previo.decode())
                except ValueError:
                    codigo_id = None
                # Si el commit de aquella vez falló, la clave apunta a un código que no existe: se trata como nueva.
                fila = (
                    await session.execute(
                        select(ReferralCode).where(ReferralCode.id == codigo_id, ReferralCode.tenant_id == tenant_id)
                    )
                ).scalar_one_or_none() if codigo_id else None
                if fila is not None:
                    if fila.estado != "activo":
                        # Una clave vieja reintentada después de otra rotación: el código que rotó ya está retirado.
                        # Se devuelve el vigente, sin rotar otra vez.
                        vigente = await _activo(session, tenant_id)
                        if vigente is not None:
                            return vigente.codigo, True
                    log.info("referral_regenerar_replay", tenant_id=str(tenant_id), codigo_id=str(fila.id))
                    return fila.codigo, True
            await session.execute(
                update(ReferralCode)
                .where(ReferralCode.tenant_id == tenant_id, ReferralCode.estado == "activo")
                .values(estado="retirado", updated_at=func.now())
            )
            nuevo = await _insertar(session, tenant_id)
            if nuevo is None:  # un GET mi-codigo concurrente (sin candado) pudo insertar: 503, se reintenta
                raise ErrorReferidos(503, "codigo_no_disponible", "No se pudo generar un código.")
            try:
                await redis.set(llave, str(nuevo.id), ex=_TTL_IDEMPOTENCIA)
            except Exception as exc:
                raise ErrorReferidos(503, "idempotencia_no_disponible", "Inténtalo de nuevo en un momento.") from exc
            log.info("referral_codigo_regenerado", tenant_id=str(tenant_id), codigo_id=str(nuevo.id))
            return nuevo.codigo, False


# --------------------------------------------------------------------------- programa (informativo)
async def recompensas_vigentes() -> dict[str, Any]:
    """Estado del programa y lo que hoy paga, solo informativo (al calificar se congela lo vigente de ese día)."""
    vendedor = primer_vendedor()
    if vendedor is None:
        return {"activo": False, "espera_dias": None, "recompensas": []}
    try:
        config = await programa.leer(vendedor)
    except LookupError:
        return {"activo": False, "espera_dias": None, "recompensas": []}
    recompensas = [
        {
            "plan": plan,
            "plan_nombre": PLANS_BY_ID[plan].name if plan in PLANS_BY_ID else plan,
            "referidor": montos["referidor"],
            "referido": montos["referido"],
        }
        for plan, montos in config["recompensas"].items()
    ]
    return {"activo": bool(config["activo"]), "espera_dias": config["espera_dias"], "recompensas": recompensas}


# --------------------------------------------------------------------------- mis referidos
@dataclass(frozen=True)
class _Cursor:
    ts: datetime
    id: uuid.UUID


def _cursor(fila: Referral) -> str:
    return base64.urlsafe_b64encode(f"{fila.created_at.isoformat()}|{fila.id}".encode()).decode()


def _parse_cursor(raw: str) -> _Cursor:
    try:
        ts, _, fid = base64.urlsafe_b64decode(raw.encode()).decode().partition("|")
        return _Cursor(datetime.fromisoformat(ts), uuid.UUID(fid))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ErrorReferidos(400, "cursor_invalido", "El cursor de paginación no es válido.") from exc


def _item(fila: Referral) -> dict[str, Any]:
    """La vista pública de un referido: nada del otro negocio salvo el nombre que ya conoce el referidor."""
    plan = PLANS_BY_ID.get(fila.plan_id) if fila.plan_id else None
    return {
        "id": fila.id,
        "nombre": fila.referido_nombre,
        "estado": fila.estado,
        "plan": fila.plan_id,
        "plan_nombre": plan.name if plan else None,
        "recompensa": fila.recompensa_referidor,
        "libera_en": fila.libera_en if fila.estado == "en_espera" else None,
        "otorgado_en": fila.otorgado_en,
        "motivo_publico": fila.motivo_publico,
        "created_at": fila.created_at,
    }


async def listar_referidos(
    tenant_id: uuid.UUID, *, estado: str | None = None, cursor: str | None = None, limit: int = 20
) -> dict[str, Any]:
    if estado is not None and estado not in ESTADOS:
        raise ErrorReferidos(422, "estado_invalido", f"El estado debe ser uno de {', '.join(ESTADOS)}.")
    consulta = select(Referral).where(Referral.tenant_id == tenant_id)
    if estado is not None:
        consulta = consulta.where(Referral.estado == estado)
    if cursor:
        c = _parse_cursor(cursor)
        consulta = consulta.where(
            or_(Referral.created_at < c.ts, and_(Referral.created_at == c.ts, Referral.id < c.id))
        )
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            filas = list(
                (
                    await session.execute(
                        consulta.order_by(Referral.created_at.desc(), Referral.id.desc()).limit(limit + 1)
                    )
                )
                .scalars()
                .all()
            )
            resumen = (
                await session.execute(
                    select(
                        func.coalesce(
                            func.sum(Referral.recompensa_referidor).filter(Referral.estado == "otorgado"), 0
                        ),
                        func.coalesce(
                            func.sum(Referral.recompensa_referidor).filter(Referral.estado == "en_espera"), 0
                        ),
                        func.count().filter(Referral.estado.in_(_ACTIVOS)),
                        func.count(),
                    ).where(Referral.tenant_id == tenant_id)
                )
            ).one()
            por_estado = {e: 0 for e in ESTADOS}
            por_estado.update(
                {
                    e: int(n)
                    for e, n in (
                        await session.execute(
                            select(Referral.estado, func.count())
                            .where(Referral.tenant_id == tenant_id)
                            .group_by(Referral.estado)
                        )
                    ).all()
                }
            )
    hay_mas = len(filas) > limit
    filas = filas[:limit]
    return {
        "items": [_item(f) for f in filas],
        "next_cursor": _cursor(filas[-1]) if hay_mas and filas else None,
        "resumen": {
            "creditos_ganados": int(resumen[0]),
            "creditos_en_espera": int(resumen[1]),
            "referidos_activos": int(resumen[2]),
            "referidos_total": int(resumen[3]),
            "por_estado": por_estado,
        },
    }
