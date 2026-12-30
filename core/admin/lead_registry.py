"""Registro de contribuciones de packs a la vista global de leads (ADR-0056).

Un lead es un `Customer` (ADR-0022). La vista global vive en el core
(`/admin/leads`) y muestra columnas del core **más** las que aporta cada pack
habilitado para el tenant. El core NO importa packs (invariante nº5): los packs
se registran aquí desde su `on_activate()`.

Contrato:

    lead_registry.register(
        "pack_cobranza",
        columns=[LeadColumn(key="saldo", label="Saldo"), ...],
        resolver=async def (customer_ids) -> {customer_id: {key: value}},
    )

El `resolver` recibe la lista de `customer_id` de la página y devuelve, por
cliente, los valores de sus columnas. Un provider que falla se ignora (la vista
global nunca se cae por un pack).

Filtros (HU-UX-16): un pack puede declarar `filters` (clave, etiqueta y opciones
cerradas) y un `filter_query(clave, valor)` que devuelve un `SELECT` de una sola
columna con los `customer_id` que cumplen. El core lo usa como `Customer.id IN (…)`
sin conocer las tablas del pack. Una clave o un valor fuera de las opciones se
rechaza antes de llamar al pack.

Línea de tiempo (HU-CRM-04, ADR-0147, enmienda de esta ADR): un pack puede aportar `timeline`,
`async (customer_id, cursor, limit) -> [TimelineEvent]` con sus eventos del cliente del más nuevo
al más viejo y estrictamente anteriores al `cursor` `(at, source, id)`. `antes_del_cursor` arma
ese filtro en SQL: con varias fuentes hay empates de hora y un cursor solo por fecha perdería o
repetiría eventos al paginar.

Edición desde la ficha (ADR-0149, enmienda de esta ADR): un pack puede aportar `edicion`, con los
`campos` que una persona puede cambiar en la ficha del cliente (opciones cerradas o texto corto),
`leer(customer_id)` con sus valores actuales (códigos, no etiquetas) y `escribir(customer_id,
valores)`. El core valida claves y valores contra `campos` antes de llamar al pack, así que el
pack solo recibe valores admitidos y el core sigue sin conocer sus tablas.

Relación con el cliente (HU-CRM-12, ADR-0179 decisión 4): un pack puede aportar `relacion`
(`LeadRelacion`). `con_datos(ids)` es el SQL que define «este cliente tiene datos reales en el
módulo» (un `SELECT customer_id`); de ahí salen los iconos veraces de la columna Agentes y el
filtro `agente=` de la lista. Sin `relacion` se conserva la heurística de las columnas.
`ficha` y `detalle` quedan declaradas para HU-CRM-14 (ficha en el prompt y tool de historial).

Contadores por opción (HU-CRM-17): un pack puede aportar `facet_query(clave)`, un `SELECT customer_id,
valor` con el valor que cada cliente tiene para el filtro `clave` (a lo sumo una fila por cliente). El core
lo agrupa en una sola consulta acotada a los clientes de la lista y devuelve cuántos hay por opción, sin
conocer las tablas del pack. Los clientes sin fila cuentan como «sin valor».

Sumas por opción (HU-CRM-24): un pack puede aportar `medida_query(medida)`, un `SELECT customer_id, monto`
con la cifra que cada cliente aporta a una suma (a lo sumo una fila por cliente). Con `resumen=<medida>` el
core la une a `facet_query` y devuelve cuánto suma cada opción, con las mismas reglas de los contadores.

Eliminar un cliente (ADR-0236): un pack puede aportar `impide_eliminar(customer_id)`, que devuelve un motivo corto
en español si el cliente tiene algo vivo en el módulo (una suscripción, una cita agendada…) o `None`. El core rechaza
el borrado con ese motivo. Se consulta a todos los packs registrados, también a los apagados: sus crons siguen vivos.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import String, and_, cast, or_

LeadResolver = Callable[[list[uuid.UUID]], Awaitable[dict[uuid.UUID, dict[str, Any]]]]
LeadFilterQuery = Callable[[str, str], Awaitable[Any]]  # (clave, valor) -> Select[customer_id]
LeadFacetQuery = Callable[[str], Awaitable[Any]]  # (clave) -> Select[customer_id, valor]
LeadSortQuery = Callable[[str], Awaitable[Any]]  # (orden) -> Select[customer_id, valor] o None si no es suyo
LeadMedidaQuery = Callable[[str], Awaitable[Any]]  # (medida) -> Select[customer_id, monto] o None si no es suya

LeadImpideEliminar = Callable[[uuid.UUID], Awaitable[str | None]]  # (customer_id) -> motivo o None

Cursor = tuple[datetime, str, str]  # (at, source, id) del último evento de la página anterior


@dataclass(frozen=True)
class TimelineEvent:
    """Un hecho de la historia del cliente. `link_kind`/`link_id` dicen a qué lleva (p. ej.
    `conversation`), sin que el panel conozca las rutas del pack."""

    at: datetime  # con zona horaria
    source: str  # fuente estable: "core.conversacion", "pack_commerce.pedido"…
    id: str  # id estable dentro de la fuente (desempata el cursor)
    kind: str  # conversacion | escalacion | dato | nota | cotizacion | pedido | cita…
    title: str
    detail: str | None = None
    link_kind: str | None = None
    link_id: str | None = None


LeadTimeline = Callable[[uuid.UUID, Cursor | None, int], Awaitable[list[TimelineEvent]]]


def antes_del_cursor(col_at: Any, col_id: Any, source: str, cursor: Cursor | None) -> Any:
    """Filtro SQL de los eventos de `source` que van después del cursor (orden at, source, id desc)."""
    if cursor is None:
        return True
    c_at, c_source, c_id = cursor
    if source > c_source:
        return col_at < c_at
    if source < c_source:
        return col_at <= c_at
    return or_(col_at < c_at, and_(col_at == c_at, cast(col_id, String) < c_id))


@dataclass(frozen=True)
class LeadColumn:
    key: str
    label: str


@dataclass(frozen=True)
class LeadFilter:
    key: str
    label: str
    options: tuple[tuple[str, str], ...]  # (valor, etiqueta)


@dataclass(frozen=True)
class LeadCampoEditable:
    key: str
    label: str
    # `fecha`: fecha y hora en ISO 8601; sin zona es hora del negocio; vacío la quita (HU-CRM-21).
    # `numero`: número de cero en adelante, con punto o coma decimal y sin separador de miles; vacío lo quita
    # (HU-CRM-23). El pack aplica además su propio tope.
    tipo: Literal["opciones", "texto", "fecha", "numero"]
    options: tuple[tuple[str, str], ...] = ()  # (valor, etiqueta) si tipo == "opciones"
    max_length: int = 200


@dataclass(frozen=True)
class LeadEdicion:
    """Campos del pack que se editan desde la ficha (ADR-0149)."""

    campos: tuple[LeadCampoEditable, ...]
    leer: Callable[[uuid.UUID], Awaitable[dict[str, Any]]]
    escribir: Callable[[uuid.UUID, dict[str, str]], Awaitable[None]]


@dataclass(frozen=True)
class LeadRelacion:
    """Lo que el módulo sabe de su relación con el cliente (ADR-0179).

    `con_datos(ids)` devuelve un `SELECT customer_id` (filtrado siempre por el tenant en curso) con
    los clientes que tienen datos reales del módulo; `ids=None` es «todos los del tenant». Un
    registro que el módulo crea para cualquier cliente no cuenta como datos.
    """

    con_datos: Callable[[list[uuid.UUID] | None], Awaitable[Any]]
    # HU-CRM-14: líneas cortas para el prompt y detalle para la tool de historial. Sin usar aún.
    ficha: Callable[[list[uuid.UUID]], Awaitable[dict[uuid.UUID, str]]] | None = None
    detalle: Callable[[uuid.UUID, int], Awaitable[list[dict[str, Any]]]] | None = None


@dataclass
class LeadProvider:
    plugin_id: str
    columns: list[LeadColumn] = field(default_factory=list)
    resolver: LeadResolver | None = None
    filters: list[LeadFilter] = field(default_factory=list)
    filter_query: LeadFilterQuery | None = None
    timeline: LeadTimeline | None = None
    edicion: LeadEdicion | None = None
    # Área del cliente a la que pertenece la data del pack (Ventas, Cobranza, Agenda…).
    # El panel la usa para agrupar columnas y mostrar el icono del agente; el core no
    # conoce los nombres comerciales de los packs. Sin esto, la clave es el `plugin_id`.
    agent_key: str | None = None
    agent_name: str | None = None
    icon: str | None = None
    relacion: LeadRelacion | None = None
    facet_query: LeadFacetQuery | None = None
    # Órdenes extra de la lista que sabe resolver el pack (p. ej. `seguimiento`, HU-CRM-21).
    sort_query: LeadSortQuery | None = None
    # Cifras que el pack sabe sumar por opción de un filtro (p. ej. `valor`, HU-CRM-24).
    medida_query: LeadMedidaQuery | None = None
    # Motivo por el que el cliente no se puede eliminar todavía (ADR-0236).
    impide_eliminar: LeadImpideEliminar | None = None


# Providers del core que no son un pack y se muestran siempre (ADR-0193: el lead es del core).
SIEMPRE: frozenset[str] = frozenset({"leads"})


class LeadRegistry:
    def __init__(self) -> None:
        self._providers: dict[str, LeadProvider] = {}

    def register(
        self,
        plugin_id: str,
        columns: list[LeadColumn],
        resolver: LeadResolver | None,
        filters: list[LeadFilter] | None = None,
        filter_query: LeadFilterQuery | None = None,
        timeline: LeadTimeline | None = None,
        edicion: LeadEdicion | None = None,
        *,
        agent_key: str | None = None,
        agent_name: str | None = None,
        icon: str | None = None,
        relacion: LeadRelacion | None = None,
        facet_query: LeadFacetQuery | None = None,
        sort_query: LeadSortQuery | None = None,
        medida_query: LeadMedidaQuery | None = None,
        impide_eliminar: LeadImpideEliminar | None = None,
    ) -> None:
        """Idempotente: registrar dos veces el mismo pack reemplaza la entrada."""
        self._providers[plugin_id] = LeadProvider(
            plugin_id,
            list(columns),
            resolver,
            list(filters or []),
            filter_query,
            timeline,
            edicion,
            agent_key,
            agent_name,
            icon,
            relacion,
            facet_query,
            sort_query,
            medida_query,
            impide_eliminar,
        )

    def providers_for(self, enabled: set[str] | None) -> list[LeadProvider]:
        if enabled is None:
            return list(self._providers.values())
        return [p for pid, p in self._providers.items() if pid in enabled or pid in SIEMPRE]

    def columns_for(self, enabled: set[str] | None) -> list[LeadColumn]:
        cols: list[LeadColumn] = []
        for provider in self.providers_for(enabled):
            cols.extend(provider.columns)
        return cols

    def filter_for(self, enabled: set[str] | None, key: str) -> tuple[LeadProvider, LeadFilter] | None:
        """El provider habilitado que declara el filtro `key`, o `None`."""
        for provider in self.providers_for(enabled):
            for filtro in provider.filters:
                if filtro.key == key and provider.filter_query is not None:
                    return provider, filtro
        return None


    def facet_for(self, enabled: set[str] | None, key: str) -> tuple[LeadProvider, LeadFilter] | None:
        """El provider habilitado que declara el filtro `key` y sabe contar sus opciones, o `None`."""
        for provider in self.providers_for(enabled):
            if provider.facet_query is None:
                continue
            for filtro in provider.filters:
                if filtro.key == key:
                    return provider, filtro
        return None


lead_registry = LeadRegistry()
