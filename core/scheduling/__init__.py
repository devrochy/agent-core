"""Capacidad de agenda del core — `SchedulingCapability` (HU-INMO-06, ADR-0159).

Un pack que necesita agendar (la vertical inmobiliaria para sus visitas, cobranza, servicios
técnicos) no importa `pack-calendar` ni deja que el LLM llame dos tools: pide esta capacidad y
hace UNA escritura determinista. La implementa `pack_calendar` y se registra en `on_activate`
(molde de `core/subscriptions` y de `payment_registry`).

- El proveedor se resuelve por negocio con `capability_for_tenant(get_current_tenant_id())`
  (los packs del negocio, ADR-0206 §5); nunca con `capability_for(None)`, que sirve el de
  cualquier negocio.
- `scheduling_registry.para(solicitante=<id del pack que llama>)` devuelve un envoltorio que
  compone `referencia = f"{solicitante}:{ref_local}"` y rechaza reagendar o cancelar reservas de
  otro pack. Las operaciones no reciben `tenant_id`: lo toma el proveedor del `tenant_scope`.
- Un choque de horario NO es una excepción: `reservar`/`reagendar` devuelven
  `estado="choque"` con horarios alternativos. Las excepciones (`SchedulingError`) son
  rechazos de negocio sin alternativa (sin agenda del asesor, referencia ajena…).
- No hay `obtener`: el estado de la reserva llega por los eventos `appointment.*`.
- La implementación no guarda estado en la instancia (ni cachés de configuración ni tokens).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol, TypedDict, runtime_checkable

from core.shared.exceptions import BusinessError
from core.shared.logger import get_logger

log = get_logger(__name__)

# Clave del resultado de una tool que usó la agenda por esta capacidad: la lista de lo que ese resultado respalda, para que
# el control del proveedor de la agenda no exija SU tool a un agente que agenda con la de otro pack. Solo la pone el
# servidor (nunca sale de los argumentos del modelo).
RESPALDA_AGENDA = "_respalda_agenda"
RESPALDA_DISPONIBILIDAD = "disponibilidad"
RESPALDA_AGENDADA = "agendada"
RESPALDA_REAGENDADA = "reagendada"
RESPALDA_CANCELADA = "cancelada"
RESPALDA_CITA_EXISTENTE = "cita_existente"


class SchedulingError(BusinessError):
    """Rechazo de NEGOCIO de la agenda (HU-ARCH-18): resultado controlado, el proveedor sigue
    habilitado. `code` es estable: `sin_agenda_del_asesor`, `agenda_ambigua`, `agenda_no_interna`,
    `reserva_no_encontrada`, `cliente_invalido`, `datos_invalidos`…"""

    def __init__(self, message: str, *, code: str = "error_agenda", escalate: bool = False) -> None:
        super().__init__(message, code=code, escalate=escalate)


class Alternativas(TypedDict):
    """Horarios libres propuestos tras un choque (hora local del negocio, `HH:MM`)."""

    fecha: str
    horarios_libres: list[str]
    proximos_dias: list[dict]


class Reserva(TypedDict, total=False):
    estado: Literal["reservada", "reagendada", "cancelada", "choque"]
    # Id de la cita en la agenda (lo que correlaciona `appointment.confirmed`); la reserva se
    # identifica para `reagendar`/`cancelar` por el `ref_local` con que se reservó.
    reserva_id: str
    inicio: str
    fin: str
    motivo: str  # solo en `choque`: `occupied`, `outside_hours`, `past`…
    alternativas: Alternativas
    # `True` si la llamada repitió una `idempotency_key` y devolvió la reserva ya hecha.
    repetida: bool


@runtime_checkable
class SchedulingCapability(Protocol):
    """Interfaz del proveedor. El pack que llama verifica que `correo` sea del cliente (la capacidad no lo
    ata al `customer_id`). `referencia` e `idempotency_key` ya vienen compuestas por el core (`<solicitante>:<ref_local>`):
    solo el envoltorio la escribe, ni el LLM ni el panel la reciben."""

    async def disponibilidad(
        self, admin_id: uuid.UUID | None, desde: datetime, hasta: datetime, duracion: int
    ) -> list[datetime]: ...

    async def reservar(
        self,
        *,
        customer_id: uuid.UUID,
        admin_id: uuid.UUID | None,
        inicio: datetime,
        duracion: int,
        titulo: str,
        referencia: str,
        idempotency_key: str,
        correo: str | None = None,
    ) -> Reserva: ...

    async def reagendar(self, referencia: str, inicio: datetime) -> Reserva: ...

    async def cancelar(self, referencia: str) -> Reserva: ...


class AgendaDelSolicitante:
    """Envoltorio del core: una capacidad acotada a UN pack solicitante (ADR-0159 §1)."""

    def __init__(self, solicitante: str, capability: SchedulingCapability) -> None:
        self._solicitante = solicitante
        self._cap = capability

    @property
    def solicitante(self) -> str:
        return self._solicitante

    def _compone(self, ref_local: str) -> str:
        ref = (ref_local or "").strip()
        if not ref:
            raise SchedulingError("Falta la referencia de la reserva.", code="datos_invalidos")
        return f"{self._solicitante}:{ref}"

    async def disponibilidad(
        self, admin_id: uuid.UUID | None, desde: datetime, hasta: datetime, duracion: int
    ) -> list[datetime]:
        if hasta <= desde or duracion <= 0:
            raise SchedulingError("Rango o duración inválidos.", code="datos_invalidos")
        return await self._cap.disponibilidad(admin_id, desde, hasta, duracion)

    async def reservar(
        self,
        *,
        customer_id: uuid.UUID,
        admin_id: uuid.UUID | None,
        inicio: datetime,
        duracion: int,
        titulo: str,
        ref_local: str,
        idempotency_key: str,
        correo: str | None = None,
    ) -> Reserva:
        if duracion <= 0 or not (idempotency_key or "").strip():
            raise SchedulingError("Duración o clave de idempotencia inválidas.", code="datos_invalidos")
        if inicio.tzinfo is None:
            raise SchedulingError("El inicio debe llevar zona horaria.", code="datos_invalidos")
        return await self._cap.reservar(
            customer_id=customer_id,
            admin_id=admin_id,
            inicio=inicio,
            duracion=duracion,
            titulo=titulo,
            referencia=self._compone(ref_local),
            # La clave también lleva el prefijo del solicitante: un pack no alcanza la reserva de otro repitiéndola.
            idempotency_key=f"{self._solicitante}:{idempotency_key.strip()}",
            correo=correo,
        )

    async def reagendar(self, ref_local: str, inicio: datetime) -> Reserva:
        """Solo alcanza reservas de este solicitante: el prefijo lo compone el envoltorio, así que la
        reserva de otro pack no es alcanzable (`reserva_no_encontrada`). `solicitante` lo declara quien
        llama: protege de errores del código, no es una frontera de seguridad."""
        if inicio.tzinfo is None:
            raise SchedulingError("El inicio debe llevar zona horaria.", code="datos_invalidos")
        return await self._cap.reagendar(self._compone(ref_local), inicio)

    async def cancelar(self, ref_local: str) -> Reserva:
        return await self._cap.cancelar(self._compone(ref_local))


@dataclass
class SchedulingRegistry:
    _caps: dict[str, SchedulingCapability] = field(default_factory=dict)

    def register(self, provider_id: str, capability: SchedulingCapability) -> None:
        """Idempotente: registrar dos veces el mismo proveedor reemplaza la entrada."""
        self._caps[provider_id] = capability

    def unregister(self, provider_id: str) -> None:
        self._caps.pop(provider_id, None)

    def registered_provider_ids(self) -> list[str]:
        return sorted(self._caps)

    async def capability_for_tenant(self, tenant_id: uuid.UUID) -> SchedulingCapability | None:
        """Proveedor de agenda del negocio: el registrado que está entre sus packs (ADR-0206 §5).

        Hoy hay un solo proveedor (`pack_calendar`): sin elección por negocio (no hay segundo caso).
        `None` = «agenda no disponible».
        """
        from core.agents.instalaciones_agente import packs_del_negocio
        from core.shared.tenant import tenant_scope

        async with tenant_scope(tenant_id):
            packs = await packs_del_negocio(tenant_id)
        habilitados = sorted(pid for pid in self._caps if pid in packs)
        if not habilitados:
            return None
        return self._caps[habilitados[0]]

    async def para(self, *, solicitante: str) -> AgendaDelSolicitante | None:
        """Agenda del negocio ACTUAL acotada al pack `solicitante`; `None` si el negocio no tiene agenda."""
        from core.shared.tenant import get_current_tenant_id

        if not solicitante or ":" in solicitante:
            raise SchedulingError("El solicitante debe ser el id de un pack.", code="datos_invalidos")
        tenant_id = get_current_tenant_id()
        if tenant_id is None:
            raise SchedulingError("Sin negocio activo.", code="sin_negocio")
        cap = await self.capability_for_tenant(tenant_id)
        return None if cap is None else AgendaDelSolicitante(solicitante, cap)


scheduling_registry = SchedulingRegistry()
