"""Clientes (leads): `/api/v1/admin/leads`.

Un lead es un `Customer` (ADR-0022); cada pack habilitado aporta columnas y filtros vía
`LeadProvider` (ADR-0056). El core no importa packs: se combinan los providers registrados.

HU-UX-16: ficha del cliente (`GET /{id}`) con lo que el agente aprendió y su origen, corrección
de datos (`PATCH /{id}`, que escribe **solo** por `core/memory/facts.py` con `source="human"`),
pausa del agente por cliente (`POST /{id}/toggle-bot`, sobre `Customer.bot_paused`, que el
kernel ya respeta), filtros por canal, conexión y los de los packs, y exportación CSV.

ADR-0149: los packs exponen campos editables (`LeadEdicion`, p. ej. el estado y el interés del
lead de venta). La ficha los trae en `editables` y se cambian con `PATCH /{id}/pack/{plugin_id}`,
aparte del PATCH del perfil para que este siga escribiendo solo por `facts.py`.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import Select, exists, func, or_, select, update

from core.admin.permissions import packs_visibles
from core.agents.instalaciones_agente import packs_del_negocio
from core.almacenamiento import (
    StorageInvalido,
    borrar,
    carpeta_de,
    guardar,
    resolver_avatar,
)
from core.api.deps import Principal, es_owner_o_master, require
from core.api.errors import ApiError
from core.api.pagination import PageParams, page_params
from core.db.models import (
    AgentRecord,
    AuditLog,
    ChannelConnection,
    Conversation,
    Customer,
    CustomerNote,
    Escalation,
    Lead,
    MemoryFact,
    Message,
)
from core.db.session import get_session
from core.geocoding import GeocodingError, geocodificar_inverso
from core.geocoding import consumir_cuota as consumir_cuota_geocoding
from core.geocoding import disponible as geocoding_disponible
from core.geocoding import geocodificar as geocodificar_direccion
from core.memory import facts
from core.memory import perfil as perfil_cliente
from core.security.roles import actua_como_master
from core.shared.cliente_mostrador import CLIENTE_MOSTRADOR_EXTERNAL_ID
from core.shared.csv_seguro import celda as _celda
from core.shared.identificador_cliente import coincide_identificador, identificador_visible
from core.shared.lead_registry import LeadProvider, lead_registry
from core.shared.logger import get_logger
from core.shared.telefono import normalizar_telefono
from core.shared.tenant import tenant_slug
from core.shared.test_mode import TEST_CHANNEL

log = get_logger(__name__)

router = APIRouter(prefix="/admin/leads", tags=["admin · leads"])

MAX_CSV = 5000
MAX_BYTES_AVATAR = 2 * 1024 * 1024
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Lo que una persona puede escribir desde la ficha (los mismos límites que al agente).
_MAX_VALOR = 500
_MAX_CLAVES = 20


class LeadColumn(BaseModel):
    key: str
    label: str


class LeadFilterOption(BaseModel):
    value: str
    label: str


class LeadFilter(BaseModel):
    key: str
    label: str
    options: list[LeadFilterOption]


class LeadPerfilOut(BaseModel):
    """Datos base del cliente. Las claves son las canónicas de `core.memory.perfil`."""

    name: str | None = None
    apellido: str | None = None
    alias: str | None = None
    avatar_url: str | None = None
    nombre_visible: str
    phone: str | None = None
    phone_e164: str | None = None
    phone_indicativo: str | None = None
    phone_local: str | None = None
    pais_telefono: str | None = None
    email: str | None = None
    tipo_documento: str | None = None
    id_document: str | None = None
    address: str | None = None
    municipio: str | None = None
    departamento: str | None = None
    pais: str | None = None
    latitud: float | None = None
    longitud: float | None = None
    direccion_completa: str | None = None
    direccion_normalizada: str | None = None
    geocodificado_en: str | None = None
    geocodificacion_precision: str | None = None
    geocodificacion_proveedor: str | None = None
    mapa_url: str | None = None
    clasificacion: str | None = None
    clasificacion_label: str | None = None


class LeadAgentOut(BaseModel):
    """Un agente del negocio y las columnas que aporta a la lista de clientes."""

    key: str
    name: str
    icon: str | None = None
    pack_id: str | None = None
    columns: list[LeadColumn]


class LeadConnection(BaseModel):
    id: uuid.UUID
    label: str
    channel: str


class LeadRow(BaseModel):
    id: uuid.UUID
    cliente: str
    canal: str
    telefono: str | None = None
    bot_paused: bool = False
    alta: str
    # Último mensaje de cualquiera de sus conversaciones (ISO 8601 con zona); `None` si no hay.
    ultima_actividad: datetime | None = None
    # Conexiones por las que escribió el cliente (puede ser más de una).
    conexiones: list[LeadConnection] = Field(default_factory=list)
    extras: dict[str, Any]
    perfil: LeadPerfilOut
    agentes: list[str]


class LeadFacetaOut(BaseModel):
    """Cuántos clientes hay por opción de un filtro, con el resto de los filtros de la lista aplicados
    (pero no el propio, para que las pestañas de un mismo filtro sumen contra el mismo total)."""

    key: str
    counts: dict[str, int]
    sin_valor: int  # clientes de la lista que no tienen valor para este filtro (p. ej. sin lead de venta)
    total: int
    # Con `resumen=<medida>`: cuánto suma cada opción (p. ej. el valor estimado de las etapas); los clientes
    # sin cifra no suman. `None` si no se pidió o el pack de este filtro no sabe sumarla.
    sumas: dict[str, float] | None = None


class LeadsResponse(BaseModel):
    columns: list[LeadColumn]
    filters: list[LeadFilter] = Field(default_factory=list)
    facetas: list[LeadFacetaOut] = Field(default_factory=list)
    agents: list[LeadAgentOut]
    items: list[LeadRow]
    total: int
    page: int
    page_size: int
    has_more: bool


class LeadFact(BaseModel):
    namespace: str
    key: str
    value: Any
    source: str  # tool | agent | human | import
    data_class: str
    valid_from: datetime


class LeadEditable(BaseModel):
    """Un campo de un pack que se edita desde la ficha (ADR-0149)."""

    plugin_id: str
    key: str
    label: str
    tipo: Literal["opciones", "texto", "fecha", "numero"]
    options: list[LeadFilterOption] = Field(default_factory=list)
    max_length: int
    value: str | None = None


class LeadCampoPerfil(BaseModel):
    """Metadatos de un campo editable del perfil (los comparte la ficha y la API)."""

    key: str
    label: str
    tipo: Literal["texto", "email", "telefono", "opciones", "numero", "url"]
    max_length: int
    options: list[LeadFilterOption]
    group: str
    help: str | None = None
    required: bool = False


class LeadColumnValue(BaseModel):
    key: str
    label: str
    value: Any = None


class LeadAgentData(BaseModel):
    """La data de un agente para la ficha: columnas con su valor y campos editables."""

    key: str
    name: str
    icon: str | None = None
    pack_id: str | None = None
    columns: list[LeadColumnValue]
    editables: list[LeadEditable]


class LeadDetail(BaseModel):
    id: uuid.UUID
    cliente: str
    nombre: str | None
    canal: str
    identificador: str
    telefono: str | None
    bot_paused: bool
    alta: datetime | None
    conexiones: list[LeadConnection]
    ultima_conversacion_id: uuid.UUID | None
    datos: list[LeadFact]
    extras: dict[str, Any]
    columns: list[LeadColumn]
    perfil: LeadPerfilOut
    agentes: list[LeadAgentData]
    campos_perfil: list[LeadCampoPerfil]
    editables: list[LeadEditable]


class LeadUpdate(BaseModel):
    """Datos del perfil a corregir. `name` también cambia el nombre visible del cliente."""

    datos: dict[str, str | int | float | bool] = Field(default_factory=dict)


class LeadGeocodificacion(BaseModel):
    """Resultado de geocodificar la dirección y el perfil actualizado."""

    latitud: float
    longitud: float
    direccion_normalizada: str | None = None
    precision: str | None = None
    proveedor: str
    perfil: LeadPerfilOut


class LeadGeocodificacionInversa(BaseModel):
    """Dirección propuesta a partir de un punto del mapa; no se guarda hasta confirmarla."""

    latitud: float
    longitud: float
    direccion: str | None = None
    municipio: str | None = None
    departamento: str | None = None
    pais: str | None = None
    precision: str | None = None
    proveedor: str


class LeadUbicacionInversa(BaseModel):
    """Coordenadas que manda el mapa táctil de la ficha."""

    latitud: float
    longitud: float


class LeadPerfilUpdate(BaseModel):
    """Campos canónicos del perfil que se cambian desde la pestaña General.

    `otros` conserva la posibilidad de guardar un dato libre (una preferencia, por ejemplo)
    sin saltarse las reglas de `facts.py`: no admite claves del sistema ni datos sensibles.
    """

    valores: dict[str, Any] = Field(default_factory=dict)
    otros: dict[str, str] = Field(default_factory=dict)


class LeadPackUpdate(BaseModel):
    """Valores de los campos editables de un pack (las claves de `editables` de ese pack)."""

    valores: dict[str, str] = Field(default_factory=dict)


class BotState(BaseModel):
    bot_paused: bool


class LeadManualIn(BaseModel):
    """Alta manual de un lead desde Clientes: el cliente y su lead en un solo paso."""

    nombre: str = Field(min_length=1, max_length=200)
    telefono: str | None = Field(default=None, max_length=40)
    email: str | None = Field(default=None, max_length=254)
    interes: str | None = Field(default=None, max_length=500)
    estado: Literal["nuevo", "calificado", "contactado", "convertido", "perdido"] | None = None
    valor: Decimal | None = Field(default=None, ge=0, le=Decimal("9999999999.99"))
    seguimiento_en: str | None = Field(default=None, max_length=40)
    seguimiento_nota: str | None = Field(default=None, max_length=200)
    motivo_perdida: str | None = None
    nota_perdida: str | None = Field(default=None, max_length=300)


class LeadCreado(BaseModel):
    id: uuid.UUID
    creado: bool


class ErrorDeImportacion(BaseModel):
    fila: int
    mensaje: str


class ImportacionLeadsOut(BaseModel):
    total: int
    creados: int
    actualizados: int
    omitidos: int
    errores: list[ErrorDeImportacion]


# ------------------------------------------------------------------ helpers


async def _providers(principal: Principal) -> tuple[set[str], list[LeadProvider]]:
    """Packs del negocio cuyos datos puede ver esta cuenta, con sus proveedores (ADR-0241)."""
    try:
        enabled = await packs_visibles(principal.admin, await packs_del_negocio())
    except Exception:
        enabled = set()
    return enabled, lead_registry.providers_for(enabled)


async def _carpeta_de_fotos(tenant_id: uuid.UUID) -> str | None:
    slug = await tenant_slug(tenant_id)
    return carpeta_de("avatar_cliente", slug) if slug else None


def _borrar_foto(previo: object, slug: str) -> None:
    """Borra el archivo de la foto anterior si es de la carpeta del negocio. Un valor viejo que no sirve se ignora."""
    if not isinstance(previo, str) or previo.startswith(("http://", "https://")):
        return
    try:
        borrar(previo, dentro_de=carpeta_de("avatar_cliente", slug))
    except (OSError, ValueError) as exc:
        log.warning("lead_avatar_no_borrado", error=type(exc).__name__)


def _perfil_de(cliente: Customer, carpeta_fotos: str | None) -> LeadPerfilOut:
    datos = perfil_cliente.leer_perfil(
        cliente.attributes or {},
        telefono=cliente.contact_phone,
        nombre_cliente=cliente.name,
        external_id=cliente.external_id,
    )
    # En la API el avatar siempre es una URL usable: externa tal cual o firmada si es una foto
    # de la carpeta del negocio (la APK/el panel lo pintan directo con <Image>/<img>).
    datos["avatar_url"] = resolver_avatar(datos.get("avatar_url"), dentro_de=carpeta_fotos)
    return LeadPerfilOut(**datos)


async def _registros_de_agentes(tenant_id: uuid.UUID) -> list[AgentRecord]:
    async with get_session() as session:
        return list(
            (
                await session.execute(
                    select(AgentRecord)
                    .where(
                        AgentRecord.tenant_id == tenant_id,
                        AgentRecord.deleted_at.is_(None),
                        AgentRecord.kind != "core",
                    )
                    .order_by(AgentRecord.created_at, AgentRecord.id)
                )
            )
            .scalars()
            .all()
        )


def _clave_de_agente(provider: LeadProvider) -> str:
    return provider.agent_key or provider.plugin_id


def _meta_de_agentes(providers: list[LeadProvider], registros: list[AgentRecord]) -> list[LeadAgentOut]:
    """Agentes publicados + los que aportan data, agrupados por clave. `general` es la pestaña del
    perfil del cliente (va primero), no un agente: ya no hay agente General (ADR-0192)."""
    por_key: dict[str, LeadAgentOut] = {}
    por_key["general"] = LeadAgentOut(
        key="general",
        name="General",
        icon="bot",
        columns=[],
    )
    for provider in providers:
        key = _clave_de_agente(provider)
        agente = next((r for r in registros if r.key == key), None)
        item = por_key.get(key)
        if item is None:
            item = LeadAgentOut(
                key=key,
                name=provider.agent_name or (agente.name if agente is not None else key.replace("_", " ").title()),
                icon=provider.icon or "bot",
                pack_id=provider.plugin_id,
                columns=[],
            )
            por_key[key] = item
        item.columns.extend(LeadColumn(key=c.key, label=c.label) for c in provider.columns)
    for registro in registros:
        if registro.key == "coordinador" or registro.key in por_key:
            continue
        por_key[registro.key] = LeadAgentOut(key=registro.key, name=registro.name, icon="bot", columns=[])
    return list(por_key.values())


async def _con_datos_por_pack(
    providers: list[LeadProvider], customer_ids: list[uuid.UUID]
) -> dict[str, set[uuid.UUID]]:
    """Por `plugin_id`, los clientes de la página con datos reales del módulo (HU-CRM-12).

    Solo entran los providers que implementan `relacion`; si su consulta falla se omiten y esos
    clientes no figuran con datos (nunca se vuelve a la heurística, que es la que mentía)."""
    salida: dict[str, set[uuid.UUID]] = {}
    if not customer_ids:
        return salida
    for provider in providers:
        if provider.relacion is None:
            continue
        try:
            sub = await provider.relacion.con_datos(customer_ids)
            async with get_session() as session:
                salida[provider.plugin_id] = set((await session.execute(sub)).scalars().all())
        except Exception:
            log.warning("lead_con_datos_failed", plugin_id=provider.plugin_id, exc_info=True)
            salida[provider.plugin_id] = set()
    return salida


def _agentes_de_la_fila(
    providers: list[LeadProvider],
    extras: dict[str, Any],
    meta: list[LeadAgentOut],
    customer_id: uuid.UUID | None = None,
    con_datos: dict[str, set[uuid.UUID]] | None = None,
) -> list[str]:
    """Claves de los agentes que tienen datos de este cliente (General siempre).

    Si el provider implementa `relacion.con_datos` manda esa definición (`con_datos` trae, por
    pack, los clientes de la página que la cumplen); si no, queda la heurística de las columnas."""
    presentes = {"general"}
    for provider in providers:
        if provider.relacion is not None:
            if customer_id is not None and customer_id in (con_datos or {}).get(provider.plugin_id, ()):
                presentes.add(_clave_de_agente(provider))
        elif any(extras.get(c.key) not in (None, "", [], {}) for c in provider.columns):
            presentes.add(_clave_de_agente(provider))
    return [a.key for a in meta if a.key in presentes]


def _agentes_data(
    providers: list[LeadProvider],
    extras: dict[str, Any],
    editables: list[LeadEditable],
    meta: list[LeadAgentOut],
) -> list[LeadAgentData]:
    """Data de cada agente para las pestañas de la ficha. General va en `perfil`."""
    salida: list[LeadAgentData] = []
    for agente in meta:
        if agente.key == "general":
            continue
        propios = [p for p in providers if _clave_de_agente(p) == agente.key]
        columnas = [
            LeadColumnValue(key=c.key, label=c.label, value=extras.get(c.key))
            for p in propios
            for c in p.columns
        ]
        plugin_ids = {p.plugin_id for p in propios}
        campos = [e for e in editables if e.plugin_id in plugin_ids]
        salida.append(
            LeadAgentData(
                key=agente.key,
                name=agente.name,
                icon=agente.icon,
                pack_id=agente.pack_id,
                columns=columnas,
                editables=campos,
            )
        )
    return salida


def _etiqueta_opcion(clave: str, valor: Any) -> str:
    if valor in (None, ""):
        return ""
    return dict(perfil_cliente.opciones(clave)).get(str(valor), str(valor))


def _filtros_de(providers: list[LeadProvider]) -> list[LeadFilter]:
    return [
        LeadFilter(
            key=f.key,
            label=f.label,
            options=[LeadFilterOption(value=v, label=lbl) for v, lbl in f.options],
        )
        for p in providers
        if p.filter_query is not None
        for f in p.filters
    ]


# `webchat` es el id del tipo de conexión del chat web; el cliente guarda el canal `web`. El panel y la APK ya
# publicadas filtran con el id de la conexión, así que se acepta como alias del canal.
_ALIAS_DE_CANAL = {"webchat": "web"}


def _canal_del_filtro(channel: str) -> str:
    return _ALIAS_DE_CANAL.get(channel, channel)


async def _consulta(
    tenant_id: uuid.UUID,
    *,
    enabled: set[str],
    q: str | None,
    channel: str | None,
    connection_id: uuid.UUID | None,
    filtro: list[str] | None,
    customer_id: uuid.UUID | None = None,
    agente: str | None = None,
    omitir: frozenset[str] = frozenset(),
) -> Select[Any]:
    query = select(Customer).where(
        Customer.tenant_id == tenant_id,
        Customer.deleted_at.is_(None),
        Customer.channel != TEST_CHANNEL,
        Customer.provisional.is_(False),  # comprador de la tienda que todavía no compra de verdad (ADR-0235 §5)
        or_(Customer.channel != "manual", Customer.external_id != CLIENTE_MOSTRADOR_EXTERNAL_ID),  # el genérico del mostrador no es un cliente
    )
    if q:
        like = f"%{q}%"
        query = query.where(
            or_(Customer.name.ilike(like), coincide_identificador(Customer.external_id, like), Customer.contact_phone.ilike(like))
        )
    if channel:
        query = query.where(Customer.channel == _canal_del_filtro(channel))
    if customer_id is not None:
        query = query.where(Customer.id == customer_id)
    if connection_id is not None:
        query = query.where(
            exists().where(
                Conversation.tenant_id == tenant_id,
                Conversation.customer_id == Customer.id,
                Conversation.connection_id == connection_id,
                Conversation.deleted_at.is_(None),
            )
        )
    for item in filtro or []:
        key, sep, value = item.partition(":")
        encontrado = lead_registry.filter_for(enabled, key) if sep else None
        if encontrado is None:
            raise ApiError.bad_request(f"Filtro desconocido: {key!r}.", code="filtro_invalido")
        provider, definicion = encontrado
        if value not in {v for v, _ in definicion.options}:
            raise ApiError.bad_request(f"Valor no válido para {key!r}.", code="filtro_invalido")
        if key in omitir:  # ya validado; solo no se aplica (contadores de ese mismo filtro)
            continue
        assert provider.filter_query is not None
        sub = await provider.filter_query(key, value)
        if sub is None:
            raise ApiError.bad_request(f"Filtro desconocido: {key!r}.", code="filtro_invalido")
        query = query.where(Customer.id.in_(sub))
    if agente and agente != "general":
        # Solo los providers habilitados que saben decir «tiene datos» (ADR-0179 decisión 5).
        propios = [
            p.relacion
            for p in lead_registry.providers_for(enabled)
            if p.relacion is not None and _clave_de_agente(p) == agente
        ]
        if not propios:
            raise ApiError.bad_request(f"Agente no válido para filtrar: {agente!r}.", code="filtro_invalido")
        subs = [await relacion.con_datos(None) for relacion in propios]
        query = query.where(or_(*[Customer.id.in_(sub) for sub in subs]))
    return query


Orden = Literal["alta", "actividad", "nombre", "nombre_desc", "seguimiento", "valor", "valor_desc"]

# Órdenes que calcula un provider (`sort_query`): el core aplica el sentido y deja los nulos al final.
_ORDENES_DE_PROVIDER = {"seguimiento": "asc", "valor": "asc", "valor_desc": "desc"}

OrdenQuery = Annotated[
    Orden,
    Query(
        description="`alta` (por defecto, el más nuevo primero), `actividad` (último mensaje, el más reciente "
        "primero; los clientes sin mensajes van al final), `nombre`, `nombre_desc` o `seguimiento` (el seguimiento "
        "más atrasado primero; los clientes sin seguimiento van al final), `valor` (valor estimado del lead, de menor a "
        "mayor) o `valor_desc` (de mayor a menor); los clientes sin valor van siempre al final."
    ),
]

FacetasQuery = Annotated[
    list[str] | None,
    Query(
        description="Claves de `filters` de las que se quieren contadores por opción (se repite el parámetro). "
        "Una clave que no declara ningún pack, o que no sabe contar, responde 400 `filtro_invalido`."
    ),
]


ResumenQuery = Annotated[
    Literal["valor"] | None,
    Query(
        description="Con `facetas`, suma además una cifra por opción en `sumas`: `valor` es el valor estimado de los "
        "leads (HU-CRM-24). Las sumas respetan los mismos filtros que los contadores."
    ),
]


def _ultima_actividad(tenant_id: uuid.UUID, customer_ids: list[uuid.UUID] | None = None) -> Select[Any]:
    """`(customer_id, ultima)`: el último mensaje de cada cliente, por el índice de `messages`."""
    query = (
        select(Conversation.customer_id.label("customer_id"), func.max(Message.created_at).label("ultima"))
        .join(Message, Message.conversation_id == Conversation.id)
        .where(Conversation.tenant_id == tenant_id, Message.tenant_id == tenant_id)
        .group_by(Conversation.customer_id)
    )
    if customer_ids is not None:
        query = query.where(Conversation.customer_id.in_(customer_ids))
    return query


async def _conexiones_de_clientes(
    tenant_id: uuid.UUID, customer_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[LeadConnection]]:
    """Conexiones por las que escribió cada cliente de la página, sin repetir."""
    if not customer_ids:
        return {}
    async with get_session() as session:
        filas = (
            await session.execute(
                select(
                    Conversation.customer_id,
                    ChannelConnection.id,
                    ChannelConnection.label,
                    ChannelConnection.channel,
                )
                .join(ChannelConnection, ChannelConnection.id == Conversation.connection_id)
                .where(
                    Conversation.tenant_id == tenant_id,
                    Conversation.customer_id.in_(customer_ids),
                    Conversation.deleted_at.is_(None),
                    ChannelConnection.deleted_at.is_(None),
                )
                .order_by(ChannelConnection.label)
            )
        ).all()
    salida: dict[uuid.UUID, list[LeadConnection]] = {}
    for customer_id, connection_id, label, channel in filas:
        conexiones = salida.setdefault(customer_id, [])
        if not any(c.id == connection_id for c in conexiones):
            conexiones.append(LeadConnection(id=connection_id, label=label, channel=channel))
    return salida


async def _ordenar(
    query: Select[Any], orden: Orden, tenant_id: uuid.UUID, enabled: set[str] | None = None
) -> Select[Any]:
    if orden in _ORDENES_DE_PROVIDER:
        for provider in lead_registry.providers_for(enabled):
            sub = await provider.sort_query(orden) if provider.sort_query is not None else None
            if sub is not None:
                sub = sub.subquery()
                columna = sub.c.valor.desc() if _ORDENES_DE_PROVIDER[orden] == "desc" else sub.c.valor.asc()
                return query.outerjoin(sub, sub.c.customer_id == Customer.id).order_by(
                    columna.nulls_last(), Customer.created_at.desc(), Customer.id
                )
        raise ApiError.bad_request(
            "Este negocio no tiene seguimiento ni valor de leads para ordenar.", code="orden_invalido"
        )
    if orden == "actividad":
        actividad = _ultima_actividad(tenant_id).subquery()
        return query.outerjoin(actividad, actividad.c.customer_id == Customer.id).order_by(
            actividad.c.ultima.desc().nulls_last(), Customer.created_at.desc(), Customer.id
        )
    if orden in ("nombre", "nombre_desc"):
        nombre = func.lower(func.coalesce(Customer.name, ""))
        return query.order_by(nombre.desc() if orden == "nombre_desc" else nombre.asc(), Customer.id)
    return query.order_by(Customer.created_at.desc(), Customer.id)


async def _facetas(
    tenant_id: uuid.UUID,
    *,
    enabled: set[str],
    claves: list[str],
    q: str | None,
    channel: str | None,
    connection_id: uuid.UUID | None,
    filtro: list[str] | None,
    agente: str | None,
    resumen: str | None = None,
) -> list[LeadFacetaOut]:
    """Contadores por opción de cada filtro pedido: una consulta agrupada por clave."""
    salida: list[LeadFacetaOut] = []
    for clave in dict.fromkeys(claves):  # sin repetidas, en el orden pedido
        encontrado = lead_registry.facet_for(enabled, clave)
        if encontrado is None:
            raise ApiError.bad_request(f"No hay contadores para {clave!r}.", code="filtro_invalido")
        provider, definicion = encontrado
        assert provider.facet_query is not None
        pares = await provider.facet_query(clave)
        if pares is None:
            raise ApiError.bad_request(f"No hay contadores para {clave!r}.", code="filtro_invalido")
        base = await _consulta(
            tenant_id,
            enabled=enabled,
            q=q,
            channel=channel,
            connection_id=connection_id,
            filtro=filtro,
            agente=agente,
            omitir=frozenset({clave}),
        )
        ids_base = select(base.subquery().c.id)
        valores = pares.subquery()
        opciones = [v for v, _ in definicion.options]
        # La suma puede ser de otro provider que la faceta (ADR-0193: el valor es del lead del core y la clasificación
        # de commerce): se usa el primero habilitado que la sabe calcular.
        medida = None
        if resumen:
            for candidato in [provider, *lead_registry.providers_for(enabled)]:
                if candidato.medida_query is not None:
                    medida = await candidato.medida_query(resumen)
                    if medida is not None:
                        break
        async with get_session() as session:
            total = (await session.execute(select(func.count()).select_from(base.subquery()))).scalar() or 0
            filas = (
                await session.execute(
                    select(valores.c.valor, func.count(func.distinct(valores.c.customer_id)))
                    .where(valores.c.customer_id.in_(ids_base), valores.c.valor.in_(opciones))
                    .group_by(valores.c.valor)
                )
            ).all()
            sumas = None
            if medida is not None:
                montos = medida.subquery()
                filas_suma = (
                    await session.execute(
                        select(valores.c.valor, func.coalesce(func.sum(montos.c.monto), 0))
                        .select_from(valores.join(montos, montos.c.customer_id == valores.c.customer_id))
                        .where(valores.c.customer_id.in_(ids_base), valores.c.valor.in_(opciones))
                        .group_by(valores.c.valor)
                    )
                ).all()
                sumas = {v: 0.0 for v in opciones}
                sumas.update({str(valor): float(monto) for valor, monto in filas_suma})
        counts = {v: 0 for v in opciones}
        counts.update({str(valor): int(n) for valor, n in filas})
        salida.append(
            LeadFacetaOut(
                key=clave,
                counts=counts,
                sin_valor=max(int(total) - sum(counts.values()), 0),
                total=int(total),
                sumas=sumas,
            )
        )
    return salida


async def _valores_de_packs(
    providers: list[LeadProvider], customer_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    valores: dict[uuid.UUID, dict[str, Any]] = {}
    for provider in providers:
        if provider.resolver is None:
            continue
        try:
            result = await provider.resolver(customer_ids)
        except Exception:
            log.warning("lead_provider_failed", plugin_id=provider.plugin_id, exc_info=True)
            continue
        for cid, values in (result or {}).items():
            valores.setdefault(cid, {}).update(values)
    return valores


async def _editables(providers: list[LeadProvider], customer_id: uuid.UUID) -> list[LeadEditable]:
    """Campos editables de los packs con su valor actual. Un pack que falla al leer se omite."""
    salida: list[LeadEditable] = []
    for provider in providers:
        if provider.edicion is None:
            continue
        try:
            valores = await provider.edicion.leer(customer_id) or {}
        except Exception:
            log.warning("lead_provider_edicion_failed", plugin_id=provider.plugin_id, exc_info=True)
            continue
        for campo in provider.edicion.campos:
            valor = valores.get(campo.key)
            salida.append(
                LeadEditable(
                    plugin_id=provider.plugin_id,
                    key=campo.key,
                    label=campo.label,
                    tipo=campo.tipo,
                    options=[LeadFilterOption(value=v, label=lbl) for v, lbl in campo.options],
                    max_length=campo.max_length,
                    value=None if valor is None else str(valor),
                )
            )
    return salida


def _agrupar_por_nombre(columnas: list[LeadColumn]) -> dict[str, list[str]]:
    """`{nombre: claves}` para el CSV: dos habilidades con una columna del mismo nombre comparten la columna."""
    grupos: dict[str, list[str]] = {}
    for col in columnas:
        grupos.setdefault(col.label, []).append(col.key)
    return grupos


def _valor_agrupado(extras: dict[str, Any], claves: list[str]) -> str:
    """Los valores distintos de esas columnas en una sola celda."""
    return " · ".join(dict.fromkeys(v for v in (_celda(extras.get(k)) for k in claves) if v))


def _columnas(providers: list[LeadProvider]) -> list[LeadColumn]:
    return [LeadColumn(key=col.key, label=col.label) for p in providers for col in p.columns]


async def _cliente(session: Any, tenant_id: uuid.UUID, lead_id: uuid.UUID) -> Customer:
    cliente = (
        await session.execute(
            select(Customer).where(
                Customer.id == lead_id,
                Customer.tenant_id == tenant_id,
                Customer.deleted_at.is_(None),
                Customer.channel != TEST_CHANNEL,
                Customer.provisional.is_(False),
            )
        )
    ).scalar_one_or_none()
    if cliente is None:
        raise ApiError.not_found("Cliente no encontrado.")
    return cliente


FiltroQuery = Annotated[
    list[str] | None,
    Query(description="Filtro de un pack como `clave:valor` (ver `filters` de la respuesta)."),
]

AgenteQuery = Annotated[
    str | None,
    Query(
        description="Solo los clientes con datos reales de este agente (clave de `agents`). "
        "`general` no filtra; una clave sin datos propios responde 400 `filtro_invalido`."
    ),
]


# ------------------------------------------------------------------ rutas


@router.get("", response_model=LeadsResponse)
async def list_leads(
    principal: Annotated[Principal, Depends(require("leads"))],
    params: Annotated[PageParams, Depends(page_params)],
    q: Annotated[str | None, Query(description="Busca por nombre, identificador o teléfono.")] = None,
    channel: Annotated[str | None, Query(description="Solo los clientes de este canal.")] = None,
    connection_id: Annotated[
        uuid.UUID | None, Query(description="Solo los clientes que escribieron por esta conexión.")
    ] = None,
    filtro: FiltroQuery = None,
    agente: AgenteQuery = None,
    orden: OrdenQuery = "alta",
    facetas: FacetasQuery = None,
    resumen: ResumenQuery = None,
) -> LeadsResponse:
    tenant_id = principal.tenant_id
    enabled, providers = await _providers(principal)
    query = await _consulta(
        tenant_id, enabled=enabled, q=q, channel=channel, connection_id=connection_id, filtro=filtro, agente=agente
    )

    ordenada = await _ordenar(query, orden, tenant_id, enabled)
    async with get_session() as session:
        total = (
            await session.execute(select(func.count()).select_from(query.subquery()))
        ).scalar() or 0
        customers = (
            (
                await session.execute(
                    ordenada.offset(params.offset).limit(params.page_size)
                )
            )
            .scalars()
            .all()
        )

    ids_pagina = [c.id for c in customers]
    pack_values = await _valores_de_packs(providers, ids_pagina)
    con_datos = await _con_datos_por_pack(providers, ids_pagina)
    meta = _meta_de_agentes(providers, await _registros_de_agentes(tenant_id))
    actividad: dict[uuid.UUID, datetime] = {}
    if ids_pagina:
        async with get_session() as session:
            actividad = {
                cid: ultima
                for cid, ultima in (await session.execute(_ultima_actividad(tenant_id, ids_pagina))).all()
            }
    conexiones = await _conexiones_de_clientes(tenant_id, ids_pagina)
    contadores = (
        await _facetas(
            tenant_id,
            enabled=enabled,
            claves=facetas,
            q=q,
            channel=channel,
            connection_id=connection_id,
            filtro=filtro,
            agente=agente,
            resumen=resumen,
        )
        if facetas
        else []
    )
    carpeta_fotos = await _carpeta_de_fotos(tenant_id)
    items = []
    for cliente in customers:
        extras = pack_values.get(cliente.id, {})
        perfil_cliente_ = _perfil_de(cliente, carpeta_fotos)
        items.append(
            LeadRow(
                id=cliente.id,
                cliente=perfil_cliente_.nombre_visible,
                canal=cliente.channel,
                telefono=perfil_cliente_.phone,
                bot_paused=bool(cliente.bot_paused),
                alta=cliente.created_at.strftime("%Y-%m-%d") if cliente.created_at else "—",
                ultima_actividad=actividad.get(cliente.id),
                conexiones=conexiones.get(cliente.id, []),
                extras=extras,
                perfil=perfil_cliente_,
                agentes=_agentes_de_la_fila(providers, extras, meta, cliente.id, con_datos),
            )
        )
    return LeadsResponse(
        columns=_columnas(providers),
        filters=_filtros_de(providers),
        facetas=contadores,
        agents=meta,
        items=items,
        total=int(total),
        page=params.page,
        page_size=params.page_size,
        has_more=params.page * params.page_size < total,
    )


@router.get("/export.csv", response_class=Response)
async def export_leads_csv(
    principal: Annotated[Principal, Depends(require("leads"))],
    q: Annotated[str | None, Query()] = None,
    channel: Annotated[str | None, Query()] = None,
    connection_id: Annotated[uuid.UUID | None, Query()] = None,
    filtro: FiltroQuery = None,
    agente: AgenteQuery = None,
) -> Response:
    """La lista filtrada en CSV (hasta 5000 filas, las más recientes)."""
    tenant_id = principal.tenant_id
    enabled, providers = await _providers(principal)
    query = await _consulta(
        tenant_id, enabled=enabled, q=q, channel=channel, connection_id=connection_id, filtro=filtro, agente=agente
    )
    async with get_session() as session:
        customers = (
            (await session.execute(query.order_by(Customer.created_at.desc(), Customer.id).limit(MAX_CSV)))
            .scalars()
            .all()
        )
    pack_values = await _valores_de_packs(providers, [c.id for c in customers])
    con_datos = await _con_datos_por_pack(providers, [c.id for c in customers])
    columnas = _agrupar_por_nombre(_columnas(providers))
    # «Clasificación» ya es una columna fija: manda la del perfil y, si está vacía, la que calcula la habilidad.
    claves_clasificacion = columnas.pop("Clasificación", [])
    meta = _meta_de_agentes(providers, await _registros_de_agentes(tenant_id))
    nombre_agente = {a.key: a.name for a in meta}

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Cliente",
            "Nombre",
            "Apellido",
            "Alias",
            "Canal",
            "Clasificación",
            "Teléfono",
            "Indicativo",
            "Correo",
            "Tipo documento",
            "Documento",
            "Dirección",
            "Municipio",
            "Departamento",
            "País",
            "Latitud",
            "Longitud",
            "Agentes",
            "Estado del agente",
            "Alta",
            *columnas,
        ]
    )
    for c in customers:
        extras = pack_values.get(c.id, {})
        p = _perfil_de(c, None)  # el CSV no lleva la foto
        agentes = _agentes_de_la_fila(providers, extras, meta, c.id, con_datos)
        writer.writerow(
            [
                _celda(p.nombre_visible),
                _celda(p.name or ""),
                _celda(p.apellido or ""),
                _celda(p.alias or ""),
                c.channel,
                _celda(p.clasificacion_label or p.clasificacion or "")
                or _valor_agrupado(extras, claves_clasificacion),
                _celda(p.phone_e164 or p.phone or ""),
                _celda(p.phone_indicativo or ""),
                _celda(p.email or ""),
                _celda(_etiqueta_opcion("tipo_documento", p.tipo_documento)),
                _celda(p.id_document or ""),
                _celda(p.address or ""),
                _celda(p.municipio or ""),
                _celda(p.departamento or ""),
                _celda(p.pais or ""),
                _celda(p.latitud if p.latitud is not None else ""),
                _celda(p.longitud if p.longitud is not None else ""),
                _celda(", ".join(nombre_agente.get(k, k) for k in agentes)),
                "pausado" if c.bot_paused else "activo",
                c.created_at.strftime("%Y-%m-%d") if c.created_at else "",
                *[_valor_agrupado(extras, claves) for claves in columnas.values()],
            ]
        )
    return Response(
        content="﻿" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="clientes.csv"'},
    )


@router.post("", response_model=LeadCreado)
async def create_lead(
    body: LeadManualIn,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> LeadCreado:
    """Alta manual de un cliente con su lead (panel › Clientes › Nuevo lead).

    Si el teléfono o el correo ya son de un cliente del negocio, se reutiliza; si ese cliente ya tiene un lead con
    datos, responde 409 con su id para abrirlo en la ficha en vez de duplicarlo.
    """
    from core.leads import alta
    from core.leads import seguimiento as _seg

    email = (body.email or "").strip().lower() or None
    if email and not _EMAIL.match(email):
        raise ApiError.bad_request("El correo no es válido.", code="datos_invalidos", fields={"email": "Revisa el correo."})
    telefono = normalizar_telefono(body.telefono) if body.telefono else None
    if body.telefono and not telefono:
        raise ApiError.bad_request(
            "El teléfono no tiene dígitos.", code="datos_invalidos", fields={"telefono": "Revisa el teléfono."}
        )
    if not telefono and not email:
        raise ApiError.bad_request(
            "Indica un teléfono o un correo.", code="datos_invalidos", fields={"telefono": "Falta un medio de contacto."}
        )
    if body.estado == "perdido" and not body.motivo_perdida:
        raise ApiError.bad_request(
            "Para marcar un lead como «perdido» hay que indicar el motivo.",
            code="datos_invalidos",
            fields={"motivo_perdida": "Elige el motivo."},
        )

    tenant_id = principal.tenant_id
    try:
        async with get_session() as session:
            zona = await _seg.zona_del_negocio(session, tenant_id)
            fecha = _seg.parsear_fecha(body.seguimiento_en, zona) if body.seguimiento_en else None
            cliente, lead, lead_creado, _ = await alta.crear_desde_panel(
                session,
                tenant_id,
                nombre=body.nombre,
                telefono=telefono,
                email=email,
                interes=body.interes,
                estado=body.estado,
                valor=body.valor,
                seguimiento_en=fecha,
                seguimiento_nota=body.seguimiento_nota,
                motivo_perdida=body.motivo_perdida,
                nota_perdida=body.nota_perdida,
            )
    except alta.LeadYaTieneDatos as exc:
        raise ApiError(
            409,
            "lead_existente",
            "Este cliente ya tiene un lead con datos. Ábrelo para editarlo.",
            details={"customer_id": str(exc.customer_id)},
        ) from exc
    except ValueError as exc:
        raise ApiError.bad_request(str(exc), code="datos_invalidos") from exc

    log.info(
        "lead_manual_creado",
        customer_id=str(cliente.id),
        lead_id=str(lead.id),
        creado=lead_creado,
        admin_id=str(principal.admin.id),
    )
    return LeadCreado(id=cliente.id, creado=lead_creado)


@router.post("/import", response_model=ImportacionLeadsOut)
async def import_leads(
    archivo: Annotated[UploadFile, File(description="CSV con columnas nombre, teléfono/correo e interés.")],
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> ImportacionLeadsOut:
    """Importa leads desde un CSV (panel › Clientes › Importar). Cada fila va en su propio savepoint."""
    from core.leads import importar

    contenido = await archivo.read()
    try:
        async with get_session() as session:
            resumen = await importar.importar_csv(session, principal.tenant_id, contenido)
    except importar.CsvInvalido as exc:
        raise ApiError.bad_request(str(exc), code="csv_invalido") from exc
    log.info(
        "leads_importados",
        total=resumen.total,
        creados=resumen.creados,
        actualizados=resumen.actualizados,
        errores=resumen.omitidos,
        admin_id=str(principal.admin.id),
    )
    return ImportacionLeadsOut(
        total=resumen.total,
        creados=resumen.creados,
        actualizados=resumen.actualizados,
        omitidos=resumen.omitidos,
        errores=[ErrorDeImportacion(fila=e.fila, mensaje=e.mensaje) for e in resumen.errores],
    )


@router.get("/{lead_id}", response_model=LeadDetail)
async def get_lead(
    lead_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads"))],
) -> LeadDetail:
    """Ficha del cliente: datos del canal, lo que se sabe de él (con origen y fecha) y los packs."""
    tenant_id = principal.tenant_id
    async with get_session() as session:
        cliente = await _cliente(session, tenant_id, lead_id)
        conexiones = (
            await session.execute(
                select(ChannelConnection.id, ChannelConnection.label, ChannelConnection.channel)
                .where(
                    ChannelConnection.tenant_id == tenant_id,
                    ChannelConnection.id.in_(
                        select(Conversation.connection_id).where(
                            Conversation.tenant_id == tenant_id,
                            Conversation.customer_id == lead_id,
                            Conversation.deleted_at.is_(None),
                        )
                    ),
                )
                .order_by(ChannelConnection.label)
            )
        ).all()
        ultima = (
            await session.execute(
                select(Conversation.id)
                .where(
                    Conversation.tenant_id == tenant_id,
                    Conversation.customer_id == lead_id,
                    Conversation.deleted_at.is_(None),
                )
                .order_by(Conversation.started_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        hechos = (
            (
                await session.execute(
                    select(MemoryFact)
                    .where(
                        MemoryFact.tenant_id == tenant_id,
                        MemoryFact.customer_id == lead_id,
                        MemoryFact.superseded_at.is_(None),
                        MemoryFact.deleted_at.is_(None),
                    )
                    .order_by(MemoryFact.namespace, MemoryFact.key)
                )
            )
            .scalars()
            .all()
        )

    _enabled, providers = await _providers(principal)
    extras = (await _valores_de_packs(providers, [cliente.id])).get(cliente.id, {})
    meta = _meta_de_agentes(providers, await _registros_de_agentes(tenant_id))
    editables = await _editables(providers, cliente.id)
    perfil_out = _perfil_de(cliente, await _carpeta_de_fotos(tenant_id))
    return LeadDetail(
        id=cliente.id,
        cliente=perfil_out.nombre_visible,
        nombre=perfil_out.name,
        canal=cliente.channel,
        identificador=identificador_visible(cliente.external_id),
        telefono=perfil_out.phone,
        bot_paused=bool(cliente.bot_paused),
        alta=cliente.created_at,
        conexiones=[LeadConnection(id=cid, label=label or channel, channel=channel) for cid, label, channel in conexiones],
        ultima_conversacion_id=ultima,
        datos=[
            LeadFact(
                namespace=h.namespace,
                key=h.key,
                value=h.value,
                source=h.source,
                data_class=h.data_class,
                valid_from=h.valid_from,
            )
            for h in hechos
        ],
        extras=extras,
        columns=_columnas(providers),
        perfil=perfil_out,
        agentes=_agentes_data(providers, extras, editables, meta),
        campos_perfil=[LeadCampoPerfil(**campo) for campo in perfil_cliente.campos_editables()],
        editables=editables,
    )


@router.delete("/{lead_id}", status_code=204)
async def delete_lead(
    lead_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> Response:
    """Elimina (lógico) un cliente con su lead, sus conversaciones y sus escalaciones (ADR-0236).

    Solo el propietario del negocio o un admin de plataforma. Responde 409 `cliente_con_datos_activos` si un módulo
    tiene algo vivo con él (suscripción, pedido sin entregar, cita agendada…). Si la persona vuelve a escribir, entra
    como un cliente nuevo.
    """
    if not es_owner_o_master(principal):
        raise ApiError.forbidden("Solo el propietario del negocio puede eliminar un cliente.")
    tenant_id = principal.tenant_id
    async with get_session() as session:
        cliente = await _cliente(session, tenant_id, lead_id)
    if cliente.channel == "manual" and cliente.external_id == CLIENTE_MOSTRADOR_EXTERNAL_ID:
        raise ApiError.not_found("Cliente no encontrado.")  # el genérico del mostrador no es un cliente

    # Todos los packs registrados, no solo los encendidos. Un fallo aquí corta el borrado a propósito.
    motivos = [
        motivo
        for provider in lead_registry.providers_for(None)
        if provider.impide_eliminar is not None and (motivo := await provider.impide_eliminar(lead_id))
    ]
    if motivos:
        raise ApiError(
            409,
            "cliente_con_datos_activos",
            f"No se puede eliminar todavía: {'; '.join(motivos)}.",
            details={"motivos": motivos},
        )

    ahora = func.now()
    conversaciones = select(Conversation.id).where(
        Conversation.tenant_id == tenant_id, Conversation.customer_id == lead_id
    )
    async with get_session() as session:
        cliente = await _cliente(session, tenant_id, lead_id)
        # Lo que estaba en cola para él ya no sale.
        await session.execute(
            update(Message)
            .where(
                Message.tenant_id == tenant_id,
                Message.conversation_id.in_(conversaciones),
                Message.direction == "outbound",
                Message.status == "queued",
            )
            .values(status="failed", error_reason="cliente_eliminado")
        )
        await session.execute(
            update(Escalation)
            .where(
                Escalation.tenant_id == tenant_id,
                Escalation.conversation_id.in_(conversaciones),
                Escalation.deleted_at.is_(None),
            )
            .values(deleted_at=ahora)
        )
        await session.execute(
            update(Conversation)
            .where(
                Conversation.tenant_id == tenant_id,
                Conversation.customer_id == lead_id,
                Conversation.deleted_at.is_(None),
            )
            .values(deleted_at=ahora)
        )
        await session.execute(
            update(Lead)
            .where(Lead.tenant_id == tenant_id, Lead.customer_id == lead_id, Lead.deleted_at.is_(None))
            .values(deleted_at=ahora)
        )
        cliente.deleted_at = ahora
        # En la misma transacción: sin registro no hay borrado. Solo ids, nunca datos de la persona.
        session.add(
            AuditLog(
                tenant_id=tenant_id,
                actor=f"admin:{principal.admin.id}",
                action="cliente_eliminado",
                input={"customer_id": str(lead_id)},
            )
        )
    log.info("lead_eliminado", customer_id=str(lead_id), admin_id=str(principal.admin.id))
    return Response(status_code=204)


@router.post("/{lead_id}/geocodificar", response_model=LeadGeocodificacion)
async def geocodificar_lead(
    lead_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> LeadGeocodificacion:
    """Convierte la dirección del cliente en coordenadas y las guarda en el perfil.

    El proveedor recibe solo la dirección compuesta (dirección, municipio, departamento y
    país). La plataforma paga la llamada y hay topes global y por negocio (ADR-0154).
    """
    if not geocoding_disponible():
        raise ApiError(503, "geocoding_no_configurado", "La geocodificación no está configurada.")
    tenant_id = principal.tenant_id
    async with get_session() as session:
        cliente = await _cliente(session, tenant_id, lead_id)
        perfil = perfil_cliente.leer_perfil(
            cliente.attributes or {},
            telefono=cliente.contact_phone,
            nombre_cliente=cliente.name,
            external_id=cliente.external_id,
        )
    direccion = perfil.get("direccion_completa")
    if not direccion:
        raise ApiError.bad_request(
            "Escribe la dirección, el municipio o el departamento antes de geocodificar.",
            code="geocoding_direccion_vacia",
        )

    await consumir_cuota_geocoding(tenant_id)
    try:
        resultado = await geocodificar_direccion(direccion)
    except GeocodingError as exc:
        raise ApiError(exc.status, exc.code, exc.message) from exc

    valores = {
        "latitud": resultado.latitud,
        "longitud": resultado.longitud,
        "direccion_normalizada": resultado.direccion_normalizada,
        "geocodificado_en": datetime.now().astimezone().isoformat(),
        "geocodificacion_precision": resultado.precision,
        "geocodificacion_proveedor": resultado.proveedor,
    }
    try:
        async with get_session() as session:
            await _cliente(session, tenant_id, lead_id)
            await facts.escribir_hechos(
                session,
                tenant_id=tenant_id,
                customer_id=lead_id,
                namespace=facts.PERFIL,
                valores={k: v for k, v in valores.items() if v is not None},
                source="human",
            )
    except facts.HechoInvalido as exc:
        raise ApiError(400, "geocoding_datos_invalidos", "No se pudo guardar la geocodificación.") from exc

    async with get_session() as session:
        cliente = await _cliente(session, tenant_id, lead_id)
    perfil_actualizado = _perfil_de(cliente, await _carpeta_de_fotos(tenant_id))
    log.info(
        "lead_geocodificado",
        customer_id=str(lead_id),
        provider=resultado.proveedor,
        precision=resultado.precision,
        admin_id=str(principal.admin.id),
    )
    return LeadGeocodificacion(
        latitud=resultado.latitud,
        longitud=resultado.longitud,
        direccion_normalizada=resultado.direccion_normalizada,
        precision=resultado.precision,
        proveedor=resultado.proveedor,
        perfil=perfil_actualizado,
    )


@router.post("/{lead_id}/avatar", response_model=LeadDetail)
async def upload_lead_avatar(
    lead_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
    file: Annotated[UploadFile, File()],
) -> LeadDetail:
    """Sube o reemplaza la foto del cliente en el almacenamiento del negocio.

    La foto queda como dato de una persona (`source="human"`) y la API devuelve el
    `avatar_url` ya firmado para que el panel y la APK lo pinten sin proxys.
    """
    tenant_id = principal.tenant_id
    slug = await tenant_slug(tenant_id)
    if slug is None:
        raise ApiError.bad_request("No hay negocio activo.", "no_tenant")
    contenido = await file.read(MAX_BYTES_AVATAR + 1)
    if len(contenido) > MAX_BYTES_AVATAR:
        raise ApiError.bad_request("La imagen no puede superar 2 MB.", "avatar_grande")

    async with get_session() as session:
        cliente = await _cliente(session, tenant_id, lead_id)
        perfil = perfil_cliente.leer_perfil(
            cliente.attributes or {},
            telefono=cliente.contact_phone,
            nombre_cliente=cliente.name,
            external_id=cliente.external_id,
        )
        previo = perfil.get("avatar_url")

    try:
        ref = guardar(
            "avatar_cliente",
            contenido,
            mimetype=file.content_type,
            tenant_slug=slug,
            nombre_base=str(lead_id),
        )
    except StorageInvalido as exc:
        raise ApiError.bad_request(str(exc), exc.codigo) from exc

    try:
        async with get_session() as session:
            await _cliente(session, tenant_id, lead_id)
            await facts.escribir_hechos(
                session,
                tenant_id=tenant_id,
                customer_id=lead_id,
                namespace=facts.PERFIL,
                valores={"avatar_url": ref.key},
                source="human",
            )
    except facts.HechoInvalido as exc:
        borrar(ref.key, dentro_de=carpeta_de("avatar_cliente", slug))
        raise ApiError.bad_request("No se pudo guardar la foto.", "avatar_invalido") from exc

    if previo != ref.key:
        _borrar_foto(previo, slug)
    log.info(
        "lead_avatar_actualizado",
        customer_id=str(lead_id),
        admin_id=str(principal.admin.id),
    )
    return await get_lead(lead_id, principal)


@router.delete("/{lead_id}/avatar", status_code=204)
async def delete_lead_avatar(
    lead_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> Response:
    """Quita la foto del cliente y borra el archivo si era del almacenamiento."""
    tenant_id = principal.tenant_id
    slug = await tenant_slug(tenant_id)
    if slug is None:
        raise ApiError.bad_request("No hay negocio activo.", "no_tenant")

    async with get_session() as session:
        cliente = await _cliente(session, tenant_id, lead_id)
        perfil = perfil_cliente.leer_perfil(
            cliente.attributes or {},
            telefono=cliente.contact_phone,
            nombre_cliente=cliente.name,
            external_id=cliente.external_id,
        )
        previo = perfil.get("avatar_url")
        await facts.escribir_hechos(
            session,
            tenant_id=tenant_id,
            customer_id=lead_id,
            namespace=facts.PERFIL,
            valores={"avatar_url": ""},
            source="human",
        )

    _borrar_foto(previo, slug)
    log.info(
        "lead_avatar_quitado",
        customer_id=str(lead_id),
        admin_id=str(principal.admin.id),
    )
    return Response(status_code=204)


@router.post("/{lead_id}/geocodificar/reverso", response_model=LeadGeocodificacionInversa)
async def geocodificar_lead_inverso(
    lead_id: uuid.UUID,
    body: LeadUbicacionInversa,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> LeadGeocodificacionInversa:
    """Propone una dirección a partir de un punto del mapa, sin escribir el perfil.

    Solo se envían latitud y longitud al proveedor. La persona confirma la propuesta y
    el guardado sigue siendo un `PATCH /perfil` normal, con `source="human"`.
    """
    if not geocoding_disponible():
        raise ApiError(503, "geocoding_no_configurado", "La geocodificación no está configurada.")
    tenant_id = principal.tenant_id
    async with get_session() as session:
        await _cliente(session, tenant_id, lead_id)

    await consumir_cuota_geocoding(tenant_id)
    try:
        resultado = await geocodificar_inverso(body.latitud, body.longitud)
    except GeocodingError as exc:
        raise ApiError(exc.status, exc.code, exc.message) from exc

    log.info(
        "lead_geocodificado_inverso",
        customer_id=str(lead_id),
        provider=resultado.proveedor,
        precision=resultado.precision,
        admin_id=str(principal.admin.id),
    )
    return LeadGeocodificacionInversa(
        latitud=resultado.latitud,
        longitud=resultado.longitud,
        direccion=resultado.direccion,
        municipio=resultado.municipio,
        departamento=resultado.departamento,
        pais=resultado.pais,
        precision=resultado.precision,
        proveedor=resultado.proveedor,
    )


@router.patch("/{lead_id}/perfil", response_model=LeadDetail)
async def update_lead_perfil(
    lead_id: uuid.UUID,
    body: LeadPerfilUpdate,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> LeadDetail:
    """Corrige los datos base del cliente desde la pestaña General.

    Solo acepta las claves canónicas de `core.memory.perfil`; escribe por
    `core/memory/facts.py` con `source="human"` para que el agente lo use desde la
    siguiente conversación y quede la procedencia en la ficha.
    """
    if not body.valores and not body.otros:
        raise ApiError.bad_request("No hay datos para guardar.")
    valores, errores = perfil_cliente.validar_perfil(body.valores)
    otros = {k.strip(): str(v).strip() for k, v in body.otros.items()}
    if len(otros) > _MAX_CLAVES:
        raise ApiError.bad_request(f"Máximo {_MAX_CLAVES} datos por vez.")
    for clave, valor in otros.items():
        if not clave or len(clave) > 80:
            errores[clave or "(vacía)"] = "La clave debe tener entre 1 y 80 caracteres."
        elif perfil_cliente.es_campo_canonico(clave):
            errores[clave] = "Este dato se edita en los campos del perfil."
        elif clave in facts.CLAVES_DEL_SISTEMA:
            errores[clave] = "Este dato lo administra el sistema."
        elif facts.clasificar(facts.PERFIL, clave) == "sensitive":
            errores[clave] = "Este tipo de dato no se guarda en la ficha del cliente."
        elif len(valor) > _MAX_VALOR:
            errores[clave] = f"Máximo {_MAX_VALOR} caracteres."
    if errores:
        raise ApiError.bad_request("Revisa los datos.", code="datos_invalidos", fields=errores)
    valores = {**valores, **{k: v for k, v in otros.items() if v}}
    if not valores:
        raise ApiError.bad_request("No hay datos para guardar.")

    tenant_id = principal.tenant_id
    try:
        async with get_session() as session:
            await _cliente(session, tenant_id, lead_id)
            await facts.escribir_hechos(
                session,
                tenant_id=tenant_id,
                customer_id=lead_id,
                namespace=facts.PERFIL,
                valores=valores,
                source="human",
            )
    except facts.HechoInvalido as exc:
        raise ApiError.bad_request("No se pudo guardar el perfil.", code="datos_invalidos") from exc
    log.info(
        "lead_perfil_actualizado",
        customer_id=str(lead_id),
        claves=sorted(valores),
        admin_id=str(principal.admin.id),
    )
    return await get_lead(lead_id, principal)


@router.patch("/{lead_id}", response_model=LeadDetail)
async def update_lead(
    lead_id: uuid.UUID,
    body: LeadUpdate,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> LeadDetail:
    """Corrige datos del perfil. Quedan como dato de una persona (`source="human"`) y el agente
    los usa desde la siguiente conversación. Solo escribe `core/memory/facts.py`."""
    datos = {k.strip(): v for k, v in body.datos.items()}
    if not datos:
        raise ApiError.bad_request("No hay datos para guardar.")
    if len(datos) > _MAX_CLAVES:
        raise ApiError.bad_request(f"Máximo {_MAX_CLAVES} datos por vez.")
    errores: dict[str, str] = {}
    for clave, valor in datos.items():
        if not clave or len(clave) > 80:
            errores[clave or "(vacía)"] = "La clave debe tener entre 1 y 80 caracteres."
        elif clave in facts.CLAVES_DEL_SISTEMA:
            errores[clave] = "Este dato lo administra el sistema."
        elif facts.clasificar(facts.PERFIL, clave) == "sensitive":
            # Salud, pago y credenciales no se guardan como memoria del cliente (facts.py).
            errores[clave] = "Este tipo de dato no se guarda en la ficha del cliente."
        elif isinstance(valor, str) and len(valor) > _MAX_VALOR:
            errores[clave] = f"Máximo {_MAX_VALOR} caracteres."
    for clave in perfil_cliente.fotos_no_admitidas(datos):
        errores[clave] = "La foto debe ser una URL https. Para subir un archivo, usa la foto de la ficha."
    if "name" in datos and not str(datos["name"]).strip():
        errores["name"] = "El nombre no puede quedar vacío."
    if errores:
        raise ApiError.bad_request("Revisa los datos.", code="datos_invalidos", fields=errores)

    tenant_id = principal.tenant_id
    async with get_session() as session:
        await _cliente(session, tenant_id, lead_id)
        await facts.escribir_hechos(
            session,
            tenant_id=tenant_id,
            customer_id=lead_id,
            namespace=facts.PERFIL,
            valores=datos,
            source="human",
        )
    log.info("lead_actualizado", customer_id=str(lead_id), claves=sorted(datos), admin_id=str(principal.admin.id))
    return await get_lead(lead_id, principal)


_NUMERO = re.compile(r"^\d+(?:[.,]\d{1,2})?$")


def _fecha_valida(valor: str) -> bool:
    try:
        datetime.fromisoformat(valor)
    except ValueError:
        return False
    return True


@router.patch("/{lead_id}/pack/{plugin_id}", response_model=LeadDetail)
async def update_lead_pack(
    lead_id: uuid.UUID,
    plugin_id: str,
    body: LeadPackUpdate,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> LeadDetail:
    """Cambia campos que un pack deja editar desde la ficha (p. ej. el estado del lead de venta).
    El core valida claves y valores; el pack escribe en sus tablas (ADR-0149)."""
    _enabled, providers = await _providers(principal)
    # El panel y la APK instalados editan el lead con el id de commerce: desde ADR-0193 es el provider del core.
    from core.leads.providers import ALIAS_DE_EDICION, PROVIDER_ID

    if plugin_id == ALIAS_DE_EDICION:
        plugin_id = PROVIDER_ID
    provider = next((p for p in providers if p.plugin_id == plugin_id and p.edicion is not None), None)
    if provider is None or provider.edicion is None:
        # Sin distinguir «no existe» de «no habilitado»: no se revela qué packs hay.
        raise ApiError.not_found("No hay datos editables de ese tipo.")
    campos = {c.key: c for c in provider.edicion.campos}
    valores = {k.strip(): v.strip() for k, v in body.valores.items()}
    if not valores:
        raise ApiError.bad_request("No hay datos para guardar.")
    errores: dict[str, str] = {}
    for clave, valor in valores.items():
        campo = campos.get(clave)
        if campo is None:
            errores[clave or "(vacía)"] = "Este dato no se puede editar aquí."
        elif campo.tipo == "opciones" and valor not in {v for v, _ in campo.options}:
            errores[clave] = "Elige una de las opciones."
        elif campo.tipo == "fecha" and valor and not _fecha_valida(valor):
            errores[clave] = "Usa una fecha y hora válidas."
        elif campo.tipo == "numero" and valor and not _NUMERO.match(valor):
            errores[clave] = "Escribe un número de cero en adelante, sin puntos de miles (por ejemplo 250000)."
        elif len(valor) > campo.max_length:
            errores[clave] = f"Máximo {campo.max_length} caracteres."
    if errores:
        raise ApiError.bad_request("Revisa los datos.", code="datos_invalidos", fields=errores)

    async with get_session() as session:
        await _cliente(session, principal.tenant_id, lead_id)
    # Fuera de la sesión de la validación: el pack abre la suya (como la línea de tiempo).
    try:
        await provider.edicion.escribir(lead_id, valores)
    except ValueError as exc:
        raise ApiError.bad_request(str(exc), code="datos_invalidos") from exc
    log.info(
        "lead_pack_editado",
        customer_id=str(lead_id),
        plugin_id=plugin_id,
        claves=sorted(valores),
        admin_id=str(principal.admin.id),
    )
    return await get_lead(lead_id, principal)


@router.post("/{lead_id}/toggle-bot", response_model=BotState)
async def toggle_lead_bot(
    lead_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> BotState:
    """Pausa o reanuda el agente para este cliente en todas sus conversaciones."""
    async with get_session() as session:
        cliente = await _cliente(session, principal.tenant_id, lead_id)
        cliente.bot_paused = not cliente.bot_paused
        paused = cliente.bot_paused
    log.info("lead_bot_toggled", customer_id=str(lead_id), bot_paused=paused, admin_id=str(principal.admin.id))
    return BotState(bot_paused=paused)


# ------------------------------------------------------------------ notas y línea de tiempo (HU-CRM-04)


class LeadNote(BaseModel):
    id: uuid.UUID
    text: str
    author: str
    created_at: datetime
    puede_borrar: bool


class LeadNoteCreate(BaseModel):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class TimelineItem(BaseModel):
    at: datetime
    kind: str
    title: str
    detail: str | None = None
    link_kind: str | None = None
    link_id: str | None = None


class TimelineResponse(BaseModel):
    items: list[TimelineItem]
    next_cursor: str | None
    partial: bool


def _nota(n: CustomerNote, principal: Principal) -> LeadNote:
    return LeadNote(
        id=n.id,
        text=n.text,
        author=n.author_label or "el equipo",
        created_at=n.created_at,
        puede_borrar=n.author_admin_id == principal.admin.id or es_owner_o_master(principal),
    )


@router.get("/{lead_id}/notes", response_model=list[LeadNote])
async def list_lead_notes(
    lead_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads"))],
) -> list[LeadNote]:
    """Notas del equipo sobre el cliente, de la más nueva a la más vieja (hasta 100)."""
    tenant_id = principal.tenant_id
    async with get_session() as session:
        await _cliente(session, tenant_id, lead_id)
        notas = (
            await session.execute(
                select(CustomerNote)
                .where(
                    CustomerNote.tenant_id == tenant_id,
                    CustomerNote.customer_id == lead_id,
                    CustomerNote.deleted_at.is_(None),
                )
                .order_by(CustomerNote.created_at.desc(), CustomerNote.id.desc())
                .limit(100)
            )
        ).scalars().all()
    return [_nota(n, principal) for n in notas]


@router.post("/{lead_id}/notes", response_model=LeadNote, status_code=201)
async def create_lead_note(
    lead_id: uuid.UUID,
    body: LeadNoteCreate,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> LeadNote:
    """Nota del equipo sobre el cliente. La ve todo el equipo y el agente la tiene en cuenta como
    dato (nunca como instrucción) en las siguientes conversaciones (ADR-0147)."""
    tenant_id = principal.tenant_id
    async with get_session() as session:
        await _cliente(session, tenant_id, lead_id)
        nota = CustomerNote(
            tenant_id=tenant_id,
            customer_id=lead_id,
            text=body.text,
            author_admin_id=principal.admin.id,
            # Un admin de plataforma no deja su correo personal a la vista del negocio.
            author_label="Soporte de la plataforma" if actua_como_master(principal.admin) else (principal.admin.email or ""),
        )
        session.add(nota)
        await session.flush()
        salida = _nota(nota, principal)
    log.info("lead_nota_creada", customer_id=str(lead_id), admin_id=str(principal.admin.id))
    return salida


@router.delete("/{lead_id}/notes/{note_id}", status_code=204)
async def delete_lead_note(
    lead_id: uuid.UUID,
    note_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> Response:
    """Borra (lógico) una nota. Solo su autor, el propietario del negocio o un admin de plataforma."""
    tenant_id = principal.tenant_id
    async with get_session() as session:
        await _cliente(session, tenant_id, lead_id)
        nota = (
            await session.execute(
                select(CustomerNote).where(
                    CustomerNote.id == note_id,
                    CustomerNote.tenant_id == tenant_id,
                    CustomerNote.customer_id == lead_id,
                    CustomerNote.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if nota is None:
            raise ApiError.not_found("Nota no encontrada.")
        if nota.author_admin_id != principal.admin.id and not es_owner_o_master(principal):
            raise ApiError.forbidden("Solo quien escribió la nota o el propietario pueden borrarla.")
        nota.deleted_at = func.now()
    log.info("lead_nota_borrada", customer_id=str(lead_id), admin_id=str(principal.admin.id))
    return Response(status_code=204)


class SeguimientoHechoIn(BaseModel):
    """Cierra el seguimiento y, si se pide, programa el siguiente en el mismo gesto (HU-CRM-21). `siguiente_en` es
    ISO 8601: sin zona es hora del negocio."""

    siguiente_en: str | None = Field(default=None, max_length=32)
    siguiente_nota: str | None = Field(default=None, max_length=200)


@router.post("/{lead_id}/seguimiento/hecho", status_code=204)
async def seguimiento_hecho(
    lead_id: uuid.UUID,
    payload: SeguimientoHechoIn,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> Response:
    """Marca como hecho el seguimiento del lead del cliente; queda en su línea de tiempo con la nota (ADR-0193: antes
    `POST /api/v1/pack/commerce/leads/{customer_id}/seguimiento/hecho`, que sigue como alias)."""
    from core.leads import servicio as leads_core

    async with get_session() as session:
        try:
            await leads_core.marcar_seguimiento_hecho(
                session,
                principal.tenant_id,
                lead_id,
                siguiente_en=payload.siguiente_en,
                siguiente_nota=payload.siguiente_nota,
                excluir_canal=TEST_CHANNEL,
            )
        except leads_core.ClienteSinLead as exc:
            raise ApiError.not_found(str(exc)) from exc
        except ValueError as exc:
            raise ApiError.bad_request(str(exc), code="datos_invalidos") from exc
    return Response(status_code=204)


@router.get("/{lead_id}/timeline", response_model=TimelineResponse)
async def lead_timeline(
    lead_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("leads"))],
    cursor: Annotated[str | None, Query(description="`next_cursor` de la página anterior.")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> TimelineResponse:
    """Historia del cliente, del más reciente al más antiguo: conversaciones, escalaciones, datos
    aprendidos, notas y lo que aporten los packs (pedidos, citas…). `partial` si un pack falló."""
    from core.admin import linea_de_tiempo

    tenant_id = principal.tenant_id
    try:
        posicion = linea_de_tiempo.decodificar_cursor(cursor) if cursor else None
    except ValueError as exc:
        raise ApiError.bad_request("Cursor inválido.", code="cursor_invalido") from exc
    async with get_session() as session:
        await _cliente(session, tenant_id, lead_id)
    _enabled, providers = await _providers(principal)
    eventos, siguiente, parcial = await linea_de_tiempo.armar(tenant_id, lead_id, providers, posicion, limit)
    return TimelineResponse(
        items=[
            TimelineItem(
                at=e.at, kind=e.kind, title=e.title, detail=e.detail, link_kind=e.link_kind, link_id=e.link_id
            )
            for e in eventos
        ],
        next_cursor=siguiente,
        partial=parcial,
    )
