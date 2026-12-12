"""Oportunidades: el pipeline comercial de la vertical (ADR-0156 §7, HU-INMO-20, SPEC-28).

Una oportunidad es un cliente (`Customer` del core, ADR-0022) que compra, arrienda o capta, con una etapa y un asesor.
El lead NO se duplica: el core sigue siendo su dueño (ADR-0193) y la vista global de leads muestra la etapa y el asesor
por el `LeadProvider` del pack (`providers.py`, ADR-0056). Este módulo es el servicio que usan el panel
(`oportunidades_api.py`), el relevo al asesor (`relevo.py`), las visitas (HU-INMO-21) y el seguimiento (HU-INMO-22).

Reglas:
- `cambiar_etapa` es la ÚNICA puerta a `Oportunidad.etapa` (lo vigila `tests/test_pack_inmobiliario_oportunidades_estatico.py`
  con AST, molde de ADR-0181). Las cerradas son terminales; el sistema y el asistente solo avanzan, una persona puede
  corregir hacia atrás una etapa abierta.
- Toda alta, cambio de etapa y reasignación deja una fila en `oportunidad_eventos` (append-only) con su actor.
- Asignación automática (`elegir_asesor`): asesores activos del negocio (su cuenta debe seguir activa y en `tenant_user`)
  que atienden la operación; si hay zona, primero los de esa zona, luego los generalistas (sin zonas) y por último
  cualquiera. Entre varios gana el que lleva más tiempo sin recibir (rotación). Se marca con `FOR UPDATE SKIP LOCKED`:
  dos conversaciones simultáneas no caen en el mismo asesor.
- Todo lo que viene de fuera es dato (invariante 7): el motivo y las notas se guardan como texto acotado, nunca se ejecutan.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import Admin, Customer, TenantUser
from core.db.session import get_owned, get_session
from core.leads.catalogo import CODIGOS_DE_MOTIVO
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario.models import (
    ETAPAS_CERRADAS,
    ETAPAS_OPORTUNIDAD,
    TIPOS_OPORTUNIDAD,
    Asesor,
    Inmueble,
    Oportunidad,
    OportunidadEvento,
)

log = get_logger(__name__)

# Operación del asesor que atiende cada tipo de oportunidad.
OPERACION_DEL_TIPO = {"compra": "venta", "arriendo": "arriendo", "captacion": "captacion"}
TIPO_DE_LA_OPERACION = {"venta": "compra", "arriendo": "arriendo", "venta_arriendo": "compra"}
NOTA_MAX = 300
ACTORES_FIJOS = ("sistema", "asistente")


class OportunidadError(Exception):
    """Rechazo de negocio con un `codigo` estable (la API lo traduce a HTTP)."""

    def __init__(self, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.codigo = codigo


@dataclass(frozen=True)
class OportunidadVista:
    """Foto inmutable de una oportunidad (el ORM no sobrevive a la sesión)."""

    id: uuid.UUID
    customer_id: uuid.UUID
    tipo: str
    etapa: str
    inmueble_id: uuid.UUID | None
    zona_id: uuid.UUID | None
    asesor_admin_id: uuid.UUID | None
    valor_estimado: Decimal | None
    motivo_perdida: str | None
    ultima_actividad_at: datetime
    cerrada_at: datetime | None
    created_at: datetime
    creada: bool = False  # True si ESTA llamada la creó
    motivo_asignacion: str | None = None  # zona | rotacion | manual | sin_asesor


def _vista(o: Oportunidad, *, creada: bool = False, motivo: str | None = None) -> OportunidadVista:
    return OportunidadVista(
        id=o.id,
        customer_id=o.customer_id,
        tipo=o.tipo,
        etapa=o.etapa,
        inmueble_id=o.inmueble_id,
        zona_id=o.zona_id,
        asesor_admin_id=o.asesor_admin_id,
        valor_estimado=o.valor_estimado,
        motivo_perdida=o.motivo_perdida,
        ultima_actividad_at=o.ultima_actividad_at,
        cerrada_at=o.cerrada_at,
        created_at=o.created_at,
        creada=creada,
        motivo_asignacion=motivo,
    )


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


def actor_de(admin_id: uuid.UUID | None) -> str:
    return f"admin:{admin_id}" if admin_id is not None else "sistema"


def _actor_valido(actor: str) -> str:
    if actor in ACTORES_FIJOS:
        return actor
    if actor.startswith("admin:"):
        try:
            uuid.UUID(actor.removeprefix("admin:"))
            return actor
        except ValueError:
            pass
    raise OportunidadError("actor_invalido", "El actor del cambio no es válido.")


def _nota(texto: str | None) -> str | None:
    limpio = (texto or "").strip()
    return limpio[:NOTA_MAX] or None


# ---------------------------------------------------------------------------------------------------- asignación
def _candidatos(tenant_id: uuid.UUID, operacion: str) -> Any:
    """Asesores activos de ESTE negocio con cuenta vigente que atienden la operación."""
    return (
        select(Asesor)
        .join(TenantUser, (TenantUser.tenant_id == Asesor.tenant_id) & (TenantUser.admin_id == Asesor.admin_id))
        .join(Admin, Admin.id == Asesor.admin_id)
        .where(
            Asesor.tenant_id == tenant_id,
            Asesor.deleted_at.is_(None),
            Asesor.activo.is_(True),
            Asesor.operaciones.any(operacion),
            Admin.active.is_(True),
            Admin.deleted_at.is_(None),
        )
    )


async def elegir_asesor(
    session: AsyncSession, tenant_id: uuid.UUID, *, tipo: str, zona_id: uuid.UUID | None
) -> tuple[uuid.UUID | None, str]:
    """Elige y marca al asesor que recibe la oportunidad. Devuelve `(admin_id, motivo)`: zona | rotacion | sin_asesor.

    Con zona: los de esa zona (motivo `zona` si hay uno solo, `rotacion` si hay varios); sin ninguno, los generalistas
    y después cualquiera. Sin zona: rotación entre los que atienden la operación."""
    base = _candidatos(tenant_id, OPERACION_DEL_TIPO[tipo])
    niveles: list[tuple[Any, str]] = []
    if zona_id is not None:
        niveles.append((base.where(Asesor.zonas.any(zona_id)), "zona"))
        niveles.append((base.where(func.cardinality(Asesor.zonas) == 0), "rotacion"))
    niveles.append((base, "rotacion"))
    for consulta, motivo in niveles:
        # SKIP LOCKED: si otra transacción está eligiendo a este asesor, esta toma el siguiente.
        asesor = (
            await session.execute(
                consulta.order_by(Asesor.ultimo_asignado_at.asc().nulls_first(), Asesor.orden_rotacion, Asesor.id)
                .limit(1)
                .with_for_update(of=Asesor, skip_locked=True)
            )
        ).scalar_one_or_none()
        if asesor is None:
            continue
        asesor.ultimo_asignado_at = datetime.now(UTC)
        if motivo == "zona":
            total = (
                await session.execute(
                    select(func.count()).select_from(
                        _candidatos(tenant_id, OPERACION_DEL_TIPO[tipo]).where(Asesor.zonas.any(zona_id)).subquery()
                    )
                )
            ).scalar_one()
            motivo = "zona" if total <= 1 else "rotacion"
        return asesor.admin_id, motivo
    return None, "sin_asesor"


# ---------------------------------------------------------------------------------------------------- eventos
async def _evento(
    session: AsyncSession,
    o: Oportunidad,
    tipo: str,
    *,
    actor: str,
    etapa_antes: str | None = None,
    etapa_despues: str | None = None,
    asesor_antes: uuid.UUID | None = None,
    asesor_despues: uuid.UUID | None = None,
    detalle: dict[str, Any] | None = None,
    dedupe_key: str | None = None,
) -> None:
    session.add(
        OportunidadEvento(
            tenant_id=o.tenant_id,
            oportunidad_id=o.id,
            tipo=tipo,
            etapa_antes=etapa_antes,
            etapa_despues=etapa_despues,
            asesor_antes=asesor_antes,
            asesor_despues=asesor_despues,
            actor=actor,
            detalle=detalle or {},
            dedupe_key=dedupe_key,
        )
    )
    await session.flush()


# ---------------------------------------------------------------------------------------------------- alta
async def _abierta(session: AsyncSession, tenant_id: uuid.UUID, customer_id: uuid.UUID, tipo: str) -> Oportunidad | None:
    return (
        await session.execute(
            select(Oportunidad).where(
                Oportunidad.tenant_id == tenant_id,
                Oportunidad.customer_id == customer_id,
                Oportunidad.tipo == tipo,
                Oportunidad.deleted_at.is_(None),
                Oportunidad.cerrada_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def _crear(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    customer_id: uuid.UUID,
    tipo: str,
    *,
    zona_id: uuid.UUID | None,
    inmueble_id: uuid.UUID | None,
    valor_estimado: Decimal | None,
    actor: str,
    asesor_admin_id: uuid.UUID | None,
) -> OportunidadVista:
    if tipo not in TIPOS_OPORTUNIDAD:
        raise OportunidadError("tipo_invalido", f"Tipo de oportunidad inválido: {tipo}.")
    cliente = await get_owned(session, Customer, customer_id, tenant_id)
    if cliente is None or cliente.deleted_at is not None:
        raise OportunidadError("cliente_inexistente", "El cliente no existe en este negocio.")
    existente = await _abierta(session, tenant_id, customer_id, tipo)
    if existente is not None:
        return _vista(existente)
    if inmueble_id is not None:
        inmueble = await get_owned(session, Inmueble, inmueble_id, tenant_id)
        if inmueble is None or inmueble.deleted_at is not None:
            raise OportunidadError("inmueble_inexistente", "El inmueble no existe en este negocio.")
        zona_id = zona_id or inmueble.zona_id
    if asesor_admin_id is not None:
        await _validar_asesor(session, tenant_id, asesor_admin_id)
        motivo = "manual"
    else:
        asesor_admin_id, motivo = await elegir_asesor(session, tenant_id, tipo=tipo, zona_id=zona_id)
    o = Oportunidad(
        tenant_id=tenant_id,
        customer_id=customer_id,
        tipo=tipo,
        etapa="nuevo",
        inmueble_id=inmueble_id,
        zona_id=zona_id,
        asesor_admin_id=asesor_admin_id,
        valor_estimado=valor_estimado,
    )
    session.add(o)
    await session.flush()
    await _evento(
        session,
        o,
        "creada",
        actor=actor,
        etapa_despues="nuevo",
        asesor_despues=asesor_admin_id,
        detalle={"motivo_asignacion": motivo},
    )
    return _vista(o, creada=True, motivo=motivo)


async def crear_oportunidad(
    customer_id: uuid.UUID,
    tipo: str,
    *,
    zona_id: uuid.UUID | None = None,
    inmueble_id: uuid.UUID | None = None,
    valor_estimado: Decimal | None = None,
    actor: str = "sistema",
    asesor_admin_id: uuid.UUID | None = None,
) -> OportunidadVista:
    """Crea la oportunidad abierta del cliente para ese tipo (idempotente) y la asigna al asesor de la zona o por rotación.

    Si el cliente ya tiene una abierta del mismo tipo la devuelve (`creada=False`) sin tocarla."""
    tenant_id = _tenant()
    actor = _actor_valido(actor)
    async with get_session() as session:
        try:
            async with session.begin_nested():
                return await _crear(
                    session,
                    tenant_id,
                    customer_id,
                    tipo,
                    zona_id=zona_id,
                    inmueble_id=inmueble_id,
                    valor_estimado=valor_estimado,
                    actor=actor,
                    asesor_admin_id=asesor_admin_id,
                )
        except IntegrityError:
            # Carrera: otra transacción creó la abierta entre el SELECT y el INSERT (único parcial).
            existente = await _abierta(session, tenant_id, customer_id, tipo)
            if existente is None:
                raise
            return _vista(existente)


# ---------------------------------------------------------------------------------------------------- etapa
async def _validar_asesor(session: AsyncSession, tenant_id: uuid.UUID, admin_id: uuid.UUID) -> None:
    activo = (
        await session.execute(
            select(Asesor.id)
            .join(TenantUser, (TenantUser.tenant_id == Asesor.tenant_id) & (TenantUser.admin_id == Asesor.admin_id))
            .join(Admin, Admin.id == Asesor.admin_id)
            .where(
                Asesor.tenant_id == tenant_id,
                Asesor.admin_id == admin_id,
                Asesor.deleted_at.is_(None),
                Asesor.activo.is_(True),
                Admin.active.is_(True),
                Admin.deleted_at.is_(None),
            )
        )
    ).first()
    if activo is None:
        raise OportunidadError("asesor_invalido", "El asesor no está activo en este negocio.")


async def cambiar_etapa(
    session: AsyncSession,
    o: Oportunidad,
    nueva: str,
    *,
    actor: str = "sistema",
    motivo_perdida: str | None = None,
    detalle: dict[str, Any] | None = None,
    dedupe_key: str | None = None,
) -> bool:
    """ÚNICA puerta a `Oportunidad.etapa`. Devuelve `True` si cambió y dejó su evento; `False` si ya estaba (no-op).

    El sistema y el asistente solo avanzan; una persona (`admin:<id>`) puede devolver una etapa abierta. Una cerrada no
    se reabre: se crea otra oportunidad."""
    nueva = (nueva or "").strip().lower()
    if nueva not in ETAPAS_OPORTUNIDAD:
        raise OportunidadError("etapa_invalida", f"Etapa inválida: {nueva}. Válidas: {', '.join(ETAPAS_OPORTUNIDAD)}.")
    actor = _actor_valido(actor)
    if o.etapa == nueva:
        return False
    if o.etapa in ETAPAS_CERRADAS:
        raise OportunidadError("oportunidad_cerrada", "La oportunidad ya está cerrada.")
    retrocede = ETAPAS_OPORTUNIDAD.index(nueva) < ETAPAS_OPORTUNIDAD.index(o.etapa)
    if retrocede and not actor.startswith("admin:"):
        return False  # el automatismo nunca deshace el avance que ya hizo una persona
    if dedupe_key is not None:
        repetido = (
            await session.execute(
                select(OportunidadEvento.id).where(
                    OportunidadEvento.tenant_id == o.tenant_id, OportunidadEvento.dedupe_key == dedupe_key
                )
            )
        ).first()
        if repetido is not None:
            return False
    antes = o.etapa
    ahora = datetime.now(UTC)
    o.etapa = nueva
    o.ultima_actividad_at = ahora
    if nueva in ETAPAS_CERRADAS:
        o.cerrada_at = ahora
        if nueva == "cerrado_perdido":
            motivo = (motivo_perdida or "").strip().lower() or None
            if motivo is not None and motivo not in CODIGOS_DE_MOTIVO:
                raise OportunidadError(
                    "motivo_invalido", f"Motivo inválido: {motivo}. Válidos: {', '.join(CODIGOS_DE_MOTIVO)}."
                )
            o.motivo_perdida = motivo
    extra = dict(detalle or {})
    if nueva == "cerrado_perdido" and o.motivo_perdida:
        extra["motivo_perdida"] = o.motivo_perdida
    await _evento(
        session, o, "etapa", actor=actor, etapa_antes=antes, etapa_despues=nueva, detalle=extra, dedupe_key=dedupe_key
    )
    return True


async def _por_id(session: AsyncSession, oportunidad_id: uuid.UUID, *, bloquear: bool = False) -> Oportunidad:
    """La oportunidad del negocio (404 si es de otro). `bloquear`: `FOR UPDATE`, para dos cambios simultáneos."""
    if bloquear:
        o = (
            await session.execute(
                select(Oportunidad)
                .where(Oportunidad.tenant_id == _tenant(), Oportunidad.id == oportunidad_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
    else:
        o = await get_owned(session, Oportunidad, oportunidad_id, _tenant())
    if o is None or o.deleted_at is not None:
        raise OportunidadError("oportunidad_inexistente", "La oportunidad no existe en este negocio.")
    return o


async def mover_etapa(
    oportunidad_id: uuid.UUID,
    etapa: str,
    *,
    actor: str = "sistema",
    motivo_perdida: str | None = None,
    nota: str | None = None,
) -> OportunidadVista:
    async with get_session() as session:
        o = await _por_id(session, oportunidad_id, bloquear=True)
        await cambiar_etapa(
            session,
            o,
            etapa,
            actor=actor,
            motivo_perdida=motivo_perdida,
            detalle={"nota": _nota(nota)} if _nota(nota) else None,
        )
        return _vista(o)


async def reasignar(oportunidad_id: uuid.UUID, asesor_admin_id: uuid.UUID, *, actor: str) -> OportunidadVista:
    """Reasignación manual (gerente). El asesor debe estar activo en este negocio."""
    actor = _actor_valido(actor)
    async with get_session() as session:
        o = await _por_id(session, oportunidad_id, bloquear=True)
        if o.cerrada_at is not None:
            raise OportunidadError("oportunidad_cerrada", "La oportunidad ya está cerrada.")
        await _validar_asesor(session, o.tenant_id, asesor_admin_id)
        if o.asesor_admin_id != asesor_admin_id:
            antes = o.asesor_admin_id
            o.asesor_admin_id = asesor_admin_id
            o.ultima_actividad_at = datetime.now(UTC)
            await _evento(
                session,
                o,
                "asignacion",
                actor=actor,
                asesor_antes=antes,
                asesor_despues=asesor_admin_id,
                detalle={"motivo_asignacion": "manual"},
            )
        return _vista(o)


async def registrar_visita(
    customer_id: uuid.UUID,
    *,
    inmueble_id: uuid.UUID | None = None,
    tipo: str | None = None,
    actor: str = "sistema",
    dedupe_key: str | None = None,
) -> OportunidadVista:
    """Una visita quedó confirmada: la oportunidad del cliente pasa a «visita» (la crea y asigna si no existe).

    Nunca retrocede: si ya está en oferta o más adelante, solo sube la actividad. Lo llama HU-INMO-21 al confirmar la
    visita; `dedupe_key` hace idempotente el reintento (`visita:<reserva>`)."""
    tenant_id = _tenant()
    actor = _actor_valido(actor)
    async with get_session() as session:
        inmueble = None
        if inmueble_id is not None:
            inmueble = await get_owned(session, Inmueble, inmueble_id, tenant_id)
            if inmueble is None or inmueble.deleted_at is not None:
                raise OportunidadError("inmueble_inexistente", "El inmueble no existe en este negocio.")
        o: Oportunidad | None = None
        if tipo is not None:
            o = await _abierta(session, tenant_id, customer_id, tipo)
        else:
            o = (
                await session.execute(
                    select(Oportunidad)
                    .where(
                        Oportunidad.tenant_id == tenant_id,
                        Oportunidad.customer_id == customer_id,
                        Oportunidad.tipo.in_(("compra", "arriendo")),
                        Oportunidad.deleted_at.is_(None),
                        Oportunidad.cerrada_at.is_(None),
                    )
                    .order_by(Oportunidad.ultima_actividad_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
        if o is None:
            tipo_nuevo = tipo or TIPO_DE_LA_OPERACION.get(inmueble.operacion if inmueble else "", "compra")
            vista = await _crear(
                session,
                tenant_id,
                customer_id,
                tipo_nuevo,
                zona_id=None,
                inmueble_id=inmueble_id,
                valor_estimado=None,
                actor=actor,
                asesor_admin_id=None,
            )
            o = await _por_id(session, vista.id)
        if inmueble_id is not None and o.inmueble_id is None:
            o.inmueble_id = inmueble_id
        await cambiar_etapa(session, o, "visita", actor=actor, dedupe_key=dedupe_key)
        return _vista(o)


# ---------------------------------------------------------------------------------------------------- lectura
async def registrar_interes(
    customer_id: uuid.UUID, *, visita_id: uuid.UUID, interesa: bool, actor: str = "asistente"
) -> uuid.UUID | None:
    """El cliente respondió la encuesta de la visita (HU-INMO-21): queda una nota en la línea de tiempo de su oportunidad
    abierta y sube su actividad. NO cambia la etapa: «oferta» es una oferta hecha (HU-INMO-42), no un interés. Devuelve el asesor
    de la oportunidad (a quien se avisa) o `None` si el cliente no tiene una abierta. Idempotente por `interes:<visita>`."""
    tenant_id = _tenant()
    actor = _actor_valido(actor)
    async with get_session() as session:
        o = (
            await session.execute(
                select(Oportunidad)
                .where(
                    Oportunidad.tenant_id == tenant_id,
                    Oportunidad.customer_id == customer_id,
                    Oportunidad.deleted_at.is_(None),
                    Oportunidad.cerrada_at.is_(None),
                )
                .order_by(Oportunidad.ultima_actividad_at.desc())
                .limit(1)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if o is None:
            return None
        clave = f"interes:{visita_id}"
        ya = (
            await session.execute(
                select(OportunidadEvento.id).where(
                    OportunidadEvento.tenant_id == tenant_id, OportunidadEvento.dedupe_key == clave
                )
            )
        ).first()
        if ya is None:
            o.ultima_actividad_at = datetime.now(UTC)
            await _evento(
                session,
                o,
                "nota",
                actor=actor,
                detalle={"interes": "me_interesa" if interesa else "no_me_interesa", "visita": str(visita_id)},
                dedupe_key=clave,
            )
        return o.asesor_admin_id


async def listar(
    *,
    etapa: str | None = None,
    asesor_admin_id: uuid.UUID | None = None,
    tipo: str | None = None,
    solo_abiertas: bool = False,
    customer_id: uuid.UUID | None = None,
    limite: int = 50,
    desplazamiento: int = 0,
) -> tuple[list[OportunidadVista], int]:
    filtros = [Oportunidad.tenant_id == _tenant(), Oportunidad.deleted_at.is_(None)]
    if etapa:
        filtros.append(Oportunidad.etapa == etapa)
    if asesor_admin_id:
        filtros.append(Oportunidad.asesor_admin_id == asesor_admin_id)
    if tipo:
        filtros.append(Oportunidad.tipo == tipo)
    if customer_id:
        filtros.append(Oportunidad.customer_id == customer_id)
    if solo_abiertas:
        filtros.append(Oportunidad.cerrada_at.is_(None))
    async with get_session() as session:
        total = (await session.execute(select(func.count()).select_from(Oportunidad).where(*filtros))).scalar_one()
        filas = (
            await session.execute(
                select(Oportunidad)
                .where(*filtros)
                .order_by(Oportunidad.ultima_actividad_at.desc(), Oportunidad.id)
                .limit(min(max(limite, 1), 200))
                .offset(max(desplazamiento, 0))
            )
        ).scalars()
        return [_vista(o) for o in filas], int(total)


async def obtener(oportunidad_id: uuid.UUID) -> OportunidadVista:
    async with get_session() as session:
        return _vista(await _por_id(session, oportunidad_id))


async def eventos_de(oportunidad_id: uuid.UUID) -> list[OportunidadEvento]:
    async with get_session() as session:
        await _por_id(session, oportunidad_id)
        return list(
            (
                await session.execute(
                    select(OportunidadEvento)
                    .where(
                        OportunidadEvento.tenant_id == _tenant(),
                        OportunidadEvento.oportunidad_id == oportunidad_id,
                    )
                    .order_by(OportunidadEvento.created_at, OportunidadEvento.id)
                )
            ).scalars()
        )


async def abierta_del_cliente(session: AsyncSession, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> Oportunidad | None:
    """La oportunidad abierta más reciente del cliente con asesor (la usa el relevo al asesor, HU-INMO-07)."""
    return (
        await session.execute(
            select(Oportunidad)
            .where(
                Oportunidad.tenant_id == tenant_id,
                Oportunidad.customer_id == customer_id,
                Oportunidad.asesor_admin_id.is_not(None),
                Oportunidad.deleted_at.is_(None),
                Oportunidad.cerrada_at.is_(None),
            )
            .order_by(Oportunidad.ultima_actividad_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
