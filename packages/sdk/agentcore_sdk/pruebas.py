"""Kit para probar un pack sin core, base de datos ni Redis (ADR-0238).

    with plataforma.usar(PlataformaDePrueba(sesiones=[SesionDePrueba([fila])])) as p:
        await _avisar_negocio(...)
    assert p.eventos[0]["topic"] == "personal.recordatorio"

`SesionDePrueba` responde lo que la prueba le da, en orden: NO ejecuta SQL ni aplica RLS. Lo que depende de la consulta
(filtros, aislamiento entre negocios, conflictos) se prueba contra Postgres en `tests/integration/`.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from agentcore_sdk.herramientas import ToolContext

NEGOCIO = uuid.UUID("00000000-0000-4000-8000-000000000001")
AGENTE = uuid.UUID("00000000-0000-4000-8000-0000000000a1")


def contexto(*, agent_id: uuid.UUID | None = AGENTE, canal: str = "whatsapp", sandbox: Any = None) -> ToolContext:
    return ToolContext(
        conversation_id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        channel=canal,
        agent_id=agent_id,
        sandbox=sandbox,
    )


class SandboxEnMemoria:
    """`Sandbox` sin Redis. Guarda copias, como el real: cambiar lo leído no cambia lo guardado."""

    def __init__(self) -> None:
        self._datos: dict[tuple[str, str], dict[str, Any]] = {}
        self._contadores: dict[str, int] = {}

    async def guardar(self, espacio: str, clave: str, valor: dict[str, Any]) -> None:
        self._datos[espacio, clave] = dict(valor)

    async def leer(self, espacio: str, clave: str) -> dict[str, Any] | None:
        valor = self._datos.get((espacio, clave))
        return dict(valor) if valor is not None else None

    async def listar(self, espacio: str) -> list[dict[str, Any]]:
        return [dict(v) for (e, _), v in self._datos.items() if e == espacio]

    async def buscar(self, espacio: str, campo: str, valor: Any) -> dict[str, Any] | None:
        return next((f for f in await self.listar(espacio) if f.get(campo) == valor), None)

    async def siguiente(self, nombre: str) -> int:
        self._contadores[nombre] = self._contadores.get(nombre, 0) + 1
        return self._contadores[nombre]


class _Resultado:
    def __init__(self, valor: Any) -> None:
        self._valor = valor

    def _filas(self) -> list[Any]:
        if self._valor is None:
            return []
        return list(self._valor) if isinstance(self._valor, list) else [self._valor]

    def scalars(self) -> _Resultado:
        return self

    def all(self) -> list[Any]:
        return self._filas()

    def first(self) -> Any:
        return next(iter(self._filas()), None)

    def scalar_one_or_none(self) -> Any:
        filas = self._filas()
        if len(filas) > 1:
            raise AssertionError("la consulta esperaba una fila y la prueba dio varias")
        return filas[0] if filas else None


class SesionDePrueba:
    """Cada `execute` devuelve el siguiente resultado: None, un valor o una lista de filas. Guarda las consultas."""

    def __init__(self, resultados: Iterable[Any] = ()) -> None:
        self._resultados = list(resultados)
        self.consultas: list[Any] = []

    async def execute(self, consulta: Any, *_: Any, **__: Any) -> _Resultado:
        self.consultas.append(consulta)
        if not self._resultados:
            raise AssertionError(f"consulta sin resultado preparado: {consulta}")
        return _Resultado(self._resultados.pop(0))

    async def flush(self) -> None:
        return None


class PlataformaDePrueba:
    """`Plataforma` en memoria. Lo que el pack emite y registra queda en `eventos`, `corridas` y `fallos`."""

    def __init__(
        self,
        *,
        negocio: uuid.UUID | None = NEGOCIO,
        zona: str = "America/Bogota",
        moneda: str = "COP",
        sesiones: Iterable[SesionDePrueba] = (),
        negocios: Iterable[uuid.UUID] = (NEGOCIO,),
        apagadas: Iterable[uuid.UUID] = (),
    ) -> None:
        self.negocio = negocio
        self.zona = ZoneInfo(zona)
        self.moneda = moneda
        self.negocios = list(negocios)
        self.apagadas = set(apagadas)
        self.eventos: list[dict[str, Any]] = []
        self.corridas: list[dict[str, Any]] = []
        self.fallos: list[dict[str, Any]] = []
        self._sesiones = list(sesiones)

    @asynccontextmanager
    async def sesion(self) -> AsyncIterator[Any]:
        if not self._sesiones:
            raise AssertionError("el pack abrió una sesión que la prueba no preparó")
        yield self._sesiones.pop(0)

    def negocio_actual(self) -> uuid.UUID | None:
        return self.negocio

    @asynccontextmanager
    async def en_negocio(self, tenant_id: uuid.UUID) -> AsyncIterator[None]:
        anterior, self.negocio = self.negocio, tenant_id
        try:
            yield
        finally:
            self.negocio = anterior

    async def zona_del_negocio(self, tenant_id: uuid.UUID | None) -> ZoneInfo:
        return self.zona

    async def moneda_del_negocio(self, session: Any, tenant_id: uuid.UUID) -> str:
        return self.moneda

    async def negocios_con_pack(self, pack_id: str) -> list[uuid.UUID]:
        return list(self.negocios)

    async def emitir_evento(
        self, session: Any, *, tenant_id: uuid.UUID, topic: str, dedupe_key: str, payload: dict[str, Any]
    ) -> bool:
        if any(e["tenant_id"] == tenant_id and e["dedupe_key"] == dedupe_key for e in self.eventos):
            return False
        self.eventos.append({"tenant_id": tenant_id, "topic": topic, "dedupe_key": dedupe_key, "payload": payload})
        return True

    async def debe_correr(self, tenant_id: uuid.UUID, tarea: str, *, ahora: datetime) -> bool:
        if self.negocio != tenant_id:
            raise RuntimeError("debe_correr: fuera de `en_negocio`")
        return tenant_id not in self.apagadas

    async def registrar_corrida(self, tenant_id: uuid.UUID, tarea: str, *, acciones: int, resumen: str) -> None:
        self.corridas.append({"tenant_id": tenant_id, "tarea": tarea, "acciones": acciones, "resumen": resumen})

    async def registrar_fallo(self, tenant_id: uuid.UUID, tarea: str, *, error_class: str) -> None:
        self.fallos.append({"tenant_id": tenant_id, "tarea": tarea, "error_class": error_class})

    def procedimientos_de(self, pack_id: str) -> list[Any]:
        return []

    def tipo_de_agente(self, modulo: Any) -> None:
        return None
