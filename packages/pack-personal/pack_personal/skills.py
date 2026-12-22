"""Tools de los recordatorios de pago propios del asistente personal (HU-PERS-06, ADR-0227 §4).

El dueño de cada recordatorio es el AGENTE que lo creó (`ToolContext.agent_id`): toda consulta filtra por
`(tenant_id, agent_id)` además de la RLS. Sin agente en el contexto, fallan cerradas. Cancelar es `deleted_at`
(sin borrado físico). La fecha, el monto, la recurrencia y el aviso los valida `reglas.py`; la moneda la fija el
servidor con la del negocio, nunca el modelo.

Los textos que ve la persona viven en el playbook y en el procedimiento, no aquí.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from core.db.models import AppSettings
from core.db.session import get_session
from core.mcp.types import BaseSkill, MCPTool, ToolContext
from core.shared.tenant import get_current_tenant_id
from core.shared.tiempo_negocio import hoy_del_negocio, zona_del_negocio
from pack_personal import avisado, reglas, sandbox
from pack_personal.models import Recordatorio

SIN_AGENTE = {"error": "No se pudo identificar al asistente: no se anota nada."}
NO_ENCONTRADO = {"error": "No encuentro ese recordatorio entre los tuyos."}
# Lo que cambia cuándo se avisa.
PROGRAMAN_EL_AVISO = frozenset({"fecha", "hora", "aviso_dias_antes", "recurrencia"})


def _agente(context: ToolContext) -> uuid.UUID | None:
    return context.agent_id


def _id(valor: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(valor))
    except ValueError:
        return None


def ficha(r: Recordatorio) -> dict[str, Any]:
    return {
        "recordatorio_id": str(r.id),
        "titulo": r.titulo,
        "fecha": r.fecha.isoformat(),
        "monto": float(r.monto) if r.monto is not None else None,
        "moneda": r.moneda,
        "recurrencia": r.recurrencia,
        "aviso_dias_antes": r.aviso_dias_antes,
        "hora": r.hora.strftime("%H:%M"),
    }


async def _moneda_del_negocio(session: Any, tenant_id: uuid.UUID) -> str:
    moneda = (
        await session.execute(
            select(AppSettings.currency).where(
                AppSettings.tenant_id == tenant_id, AppSettings.deleted_at.is_(None)
            )
        )
    ).scalar_one_or_none()
    # Una moneda mal escrita en la configuración no puede romper el alta (restricción ISO de la tabla).
    moneda = str(moneda or "").strip().upper()
    return moneda if re.fullmatch(r"[A-Z]{3}", moneda) else "COP"


async def _vivo(
    session: Any, tenant_id: uuid.UUID, agent_id: uuid.UUID, rid: uuid.UUID
) -> Recordatorio | None:
    return (
        await session.execute(
            select(Recordatorio).where(
                Recordatorio.tenant_id == tenant_id,
                Recordatorio.agent_id == agent_id,
                Recordatorio.id == rid,
                Recordatorio.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()


class PersonalSkill(BaseSkill):
    name = "personal"
    description = "Recordatorios de pago propios de la persona que usa el asistente personal"

    def get_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name="pers_crear_recordatorio",
                description=(
                    "Anota un recordatorio de un pago PROPIO de la persona (título y fecha; monto, recurrencia y "
                    "aviso previo son opcionales). Úsala solo cuando la persona confirmó lo que se va a anotar. "
                    "No sirve para cobrarle a otra persona."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "titulo": {
                            "type": "string",
                            "description": "Qué se paga, por ejemplo «la luz»",
                        },
                        "fecha": {
                            "type": "string",
                            "description": "Próxima fecha de pago (AAAA-MM-DD)",
                        },
                        "monto": {
                            "type": "number",
                            "description": "Monto, solo si la persona lo dijo",
                        },
                        "hora": {
                            "type": "string",
                            "description": "Hora del aviso (HH:MM de 24 horas), solo si la persona la dijo",
                        },
                        "recurrencia": {"type": "string", "enum": list(reglas.RECURRENCIAS)},
                        "aviso_dias_antes": {
                            "type": "integer",
                            "description": "Días de aviso previo (0 a 60)",
                        },
                    },
                    "required": ["titulo", "fecha"],
                },
                handler=self.crear,
                side_effects=True,
                simular=sandbox.simular_crear,
                sensible=True,
                side_effect="write",
            ),
            MCPTool(
                name="pers_listar_recordatorios",
                description="Lista los recordatorios de pago vigentes de la persona, con fecha y monto.",
                parameters={"type": "object", "properties": {}},
                handler=self.listar,
                solo_lectura=True,
                simular=sandbox.simular_listar,
                side_effect="read",
            ),
            MCPTool(
                name="pers_cambiar_recordatorio",
                description=(
                    "Cambia un recordatorio existente (título, fecha, monto, recurrencia o aviso previo). Lista "
                    "primero para tener su recordatorio_id y úsala solo cuando la persona confirmó el cambio."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "recordatorio_id": {"type": "string"},
                        "titulo": {"type": "string"},
                        "fecha": {"type": "string", "description": "AAAA-MM-DD"},
                        "monto": {"type": "number"},
                        "recurrencia": {"type": "string", "enum": list(reglas.RECURRENCIAS)},
                        "aviso_dias_antes": {"type": "integer"},
                        "hora": {"type": "string", "description": "HH:MM de 24 horas"},
                    },
                    "required": ["recordatorio_id"],
                },
                handler=self.cambiar,
                side_effects=True,
                simular=sandbox.simular_cambiar,
                sensible=True,
                side_effect="write",
            ),
            MCPTool(
                name="pers_cancelar_recordatorio",
                description=(
                    "Cancela un recordatorio: deja de avisarse. Lista primero para tener su recordatorio_id y úsala "
                    "solo cuando la persona confirmó la cancelación."
                ),
                parameters={
                    "type": "object",
                    "properties": {"recordatorio_id": {"type": "string"}},
                    "required": ["recordatorio_id"],
                },
                handler=self.cancelar,
                side_effects=True,
                simular=sandbox.simular_cancelar,
                sensible=True,
                side_effect="irreversible",
            ),
        ]

    # ------------------------------------------------------------------ crear
    async def crear(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        agent_id = _agente(context)
        tenant_id = get_current_tenant_id()
        if agent_id is None or tenant_id is None:
            return dict(SIN_AGENTE)
        try:
            datos = reglas.validar(arguments, hoy=await hoy_del_negocio())
        except reglas.ReglaError as exc:
            return {"error": str(exc)}
        zona = await zona_del_negocio(tenant_id)
        async with get_session() as session:
            moneda = (
                await _moneda_del_negocio(session, tenant_id) if datos.monto is not None else None
            )
            # El mismo pago en la misma fecha, ya vigente, es el mismo recordatorio: un reintento del turno trae otra
            # llamada del modelo (otra clave de idempotencia) y no debe duplicarlo.
            repetido = (
                await session.execute(
                    select(Recordatorio).where(
                        Recordatorio.tenant_id == tenant_id,
                        Recordatorio.agent_id == agent_id,
                        func.lower(Recordatorio.titulo) == datos.titulo.lower(),
                        Recordatorio.fecha == datos.fecha,
                        Recordatorio.deleted_at.is_(None),
                    )
                )
            ).scalars().first()
            if repetido is not None:
                return {"registrado": True, "ya_existe": True, **ficha(repetido)}
            try:
                avisado_para = avisado.al_programar(
                    datos.fecha, datos.hora, datos.aviso_dias_antes, datos.recurrencia,
                    zona=zona, ahora=datetime.now(UTC),
                )
            except reglas.ReglaError as exc:
                return {"error": str(exc)}
            clave = context.idempotency_key or str(uuid.uuid4())
            # INSERT … ON CONFLICT DO NOTHING y se vuelve a leer: leer-y-luego-insertar tiene una carrera.
            insertado = (
                await session.execute(
                    pg_insert(Recordatorio)
                    .values(
                        id=uuid.uuid4(),
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        customer_id=context.customer_id,
                        titulo=datos.titulo,
                        fecha=datos.fecha,
                        dia_ancla=datos.fecha.day,
                        monto=datos.monto,
                        moneda=moneda,
                        recurrencia=datos.recurrencia,
                        aviso_dias_antes=datos.aviso_dias_antes,
                        hora=datos.hora,
                        avisado_para=avisado_para,
                        idempotency_key=clave,
                    )
                    .on_conflict_do_nothing(
                        index_elements=["tenant_id", "agent_id", "idempotency_key"],
                        index_where=Recordatorio.idempotency_key.is_not(None),
                    )
                    .returning(Recordatorio.id)
                )
            ).scalar_one_or_none()
            fila = (
                await session.execute(
                    select(Recordatorio).where(
                        Recordatorio.tenant_id == tenant_id,
                        Recordatorio.agent_id == agent_id,
                        Recordatorio.idempotency_key == clave,
                    )
                )
            ).scalar_one_or_none()
            if fila is None:
                return {"error": "No se pudo anotar el recordatorio."}
            if fila.deleted_at is not None:
                # Un reintento de lo que ya se anotó y luego se canceló no lo recrea.
                return {"registrado": False, "cancelado": True, "recordatorio_id": str(fila.id)}
            return {
                "registrado": True,
                **({} if insertado is not None else {"ya_existe": True}),
                **ficha(fila),
            }

    # ------------------------------------------------------------------ listar
    async def listar(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        agent_id = _agente(context)
        tenant_id = get_current_tenant_id()
        if agent_id is None or tenant_id is None:
            return dict(SIN_AGENTE)
        async with get_session() as session:
            filas = (
                (
                    await session.execute(
                        select(Recordatorio)
                        .where(
                            Recordatorio.tenant_id == tenant_id,
                            Recordatorio.agent_id == agent_id,
                            Recordatorio.deleted_at.is_(None),
                        )
                        .order_by(Recordatorio.fecha, Recordatorio.created_at)
                    )
                )
                .scalars()
                .all()
            )
        return {"recordatorios": [ficha(r) for r in filas], "total": len(filas)}

    # ------------------------------------------------------------------ cambiar
    async def cambiar(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        agent_id = _agente(context)
        tenant_id = get_current_tenant_id()
        if agent_id is None or tenant_id is None:
            return dict(SIN_AGENTE)
        rid = _id(arguments.get("recordatorio_id"))
        if rid is None:
            return dict(NO_ENCONTRADO)
        try:
            cambios = self._cambios(arguments, hoy=await hoy_del_negocio())
        except reglas.ReglaError as exc:
            return {"error": str(exc)}
        if not cambios:
            return {"error": "No dijiste qué cambiar."}
        zona = await zona_del_negocio(tenant_id)
        async with get_session() as session:
            fila = await _vivo(session, tenant_id, agent_id, rid)
            if fila is None:
                return dict(NO_ENCONTRADO)
            # Solo si de verdad cambia cuándo avisar: reenviar la misma fecha no reprograma.
            if any(cambios[c] != getattr(fila, c) for c in PROGRAMAN_EL_AVISO & cambios.keys()):
                nuevo = {c: cambios.get(c, getattr(fila, c)) for c in PROGRAMAN_EL_AVISO}
                try:
                    reglas.cabe_aviso(nuevo["aviso_dias_antes"], nuevo["recurrencia"])
                    cambios["avisado_para"] = avisado.al_programar(
                        nuevo["fecha"], nuevo["hora"], nuevo["aviso_dias_antes"], nuevo["recurrencia"],
                        zona=zona, ahora=datetime.now(UTC),
                    )
                except reglas.ReglaError as exc:
                    return {"error": str(exc)}
            if "monto" in cambios and cambios["monto"] is not None:
                fila.moneda = fila.moneda or await _moneda_del_negocio(session, tenant_id)
            for campo, valor in cambios.items():
                setattr(fila, campo, valor)
            if "fecha" in cambios:
                fila.dia_ancla = fila.fecha.day
            await session.flush()
            return {"cambiado": True, **ficha(fila)}

    @staticmethod
    def _cambios(arguments: dict[str, Any], *, hoy: date) -> dict[str, Any]:
        cambios: dict[str, Any] = {}
        if arguments.get("titulo") is not None:
            cambios["titulo"] = reglas.titulo(arguments["titulo"])
        if arguments.get("fecha") is not None:
            cambios["fecha"] = reglas.fecha(arguments["fecha"], hoy=hoy)
        if arguments.get("monto") is not None:
            cambios["monto"] = reglas.monto(arguments["monto"])
        if arguments.get("recurrencia") is not None:
            cambios["recurrencia"] = reglas.recurrencia(arguments["recurrencia"])
        if arguments.get("aviso_dias_antes") is not None:
            cambios["aviso_dias_antes"] = reglas.aviso(arguments["aviso_dias_antes"])
        if str(arguments.get("hora") or "").strip():
            cambios["hora"] = reglas.hora(arguments["hora"])
        return cambios

    # ------------------------------------------------------------------ cancelar
    async def cancelar(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        agent_id = _agente(context)
        tenant_id = get_current_tenant_id()
        if agent_id is None or tenant_id is None:
            return dict(SIN_AGENTE)
        rid = _id(arguments.get("recordatorio_id"))
        if rid is None:
            return dict(NO_ENCONTRADO)
        async with get_session() as session:
            fila = (
                await session.execute(
                    select(Recordatorio).where(
                        Recordatorio.tenant_id == tenant_id,
                        Recordatorio.agent_id == agent_id,
                        Recordatorio.id == rid,
                    )
                )
            ).scalar_one_or_none()
            if fila is None:
                return dict(NO_ENCONTRADO)
            if fila.deleted_at is not None:
                return {
                    "cancelado": True,
                    "ya_estaba_cancelado": True,
                    "recordatorio_id": str(fila.id),
                }
            fila.deleted_at = datetime.now(UTC)
            await session.flush()
            return {"cancelado": True, "recordatorio_id": str(fila.id), "titulo": fila.titulo}


__all__ = ["PersonalSkill", "ficha"]
