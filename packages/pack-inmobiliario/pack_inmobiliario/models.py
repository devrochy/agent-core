"""Modelos de pack-inmobiliario — SQLAlchemy sobre su PROPIA Base (invariante nº5 de CLAUDE.md).

Cuatro tablas de NEGOCIO (ADR-0156 §1, HU-INMO-10/11): inmuebles, medios, asesores y captaciones (`partes` llega con HU-INMO-18/09). Todas con `tenant_id`, RLS
forzada, PK `(tenant_id, id)` y borrado lógico (`deleted_at`).

`geom` y `tsv` de `pack_inmobiliario_inmuebles` NO se mapean: `geom` lo calcula un trigger desde `lat`/`lng` y `tsv` es
una columna generada; se leen con SQL (así el modelo no necesita `geoalchemy2`, igual que pack-cobranza).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Date, DateTime, Float, Integer, Numeric, SmallInteger, Text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from core.shared.tenant import get_current_tenant_id

OPERACIONES = ("venta", "arriendo", "venta_arriendo")
ESTADOS_COMERCIALES = ("borrador", "en_validacion", "publicado", "reservado", "arrendado", "vendido", "retirado")
OPERACIONES_ASESOR = ("venta", "arriendo", "captacion")
ESTADOS_CAPTACION = ("borrador", "enviada", "en_validacion", "aprobada", "rechazada")


def utcnow() -> datetime:
    return datetime.now(UTC)


def _tenant_or_raise() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


class TenantMixin:
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, nullable=False, default=_tenant_or_raise
    )


class Base(DeclarativeBase):
    pass


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


class Inmueble(TenantMixin, Base):
    """La entidad central de la vertical: precio, características y ubicación de un inmueble del negocio."""

    __tablename__ = "pack_inmobiliario_inmuebles"

    id: Mapped[uuid.UUID] = _uuid_pk()
    codigo: Mapped[str] = mapped_column(Text, nullable=False)
    operacion: Mapped[str] = mapped_column(Text, nullable=False)  # venta | arriendo | venta_arriendo
    tipo: Mapped[str] = mapped_column(Text, nullable=False)  # validado contra `tipos_inmueble` de la configuración
    estado_comercial: Mapped[str] = mapped_column(Text, default="borrador")
    estado_fisico: Mapped[str | None] = mapped_column(Text, default=None)
    precio_venta: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    canon_mensual: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    valor_administracion: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    moneda: Mapped[str] = mapped_column(Text, default="COP")
    habitaciones: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    banos: Mapped[Decimal | None] = mapped_column(Numeric(3, 1), default=None)
    area_construida_m2: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), default=None)
    area_privada_m2: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), default=None)
    area_lote_m2: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), default=None)
    estrato: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    parqueaderos: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    piso: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    antiguedad_anios: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    # Cierre real (HU-INMO-33): se captura al pasar a arrendado o vendido y alimenta los comparables.
    precio_cierre: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    cerrado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    caracteristicas: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    titulo: Mapped[str | None] = mapped_column(Text, default=None)
    descripcion: Mapped[str | None] = mapped_column(Text, default=None)
    # La dirección exacta es reservada (D-SPEC-28-8): solo se muestra según `revelar_direccion`.
    direccion: Mapped[str | None] = mapped_column(Text, default=None)
    barrio_texto: Mapped[str | None] = mapped_column(Text, default=None)
    zona_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)  # FK compuesta en HU-INMO-12
    ciudad: Mapped[str | None] = mapped_column(Text, default=None)
    lat: Mapped[float | None] = mapped_column(Float, default=None)
    lng: Mapped[float | None] = mapped_column(Float, default=None)
    ubicacion_fuente: Mapped[str | None] = mapped_column(Text, default=None)  # pin | panel | geocodificador:<x> | import
    ubicacion_precision: Mapped[str | None] = mapped_column(Text, default=None)
    ubicacion_confirmada_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    propietario_customer_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    asesor_admin_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    captacion_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    publicado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    actualizado_por: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    # HU-INMO-39: estado del aviso de baja de precio (marca de agua sobre el historial y último aviso). Solo `precio.py` los escribe.
    precio_bajo_revisado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    precio_bajo_avisado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    custom: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Medio(TenantMixin, Base):
    """Foto, plano o video de un inmueble. El archivo vive en `core.almacenamiento` (`storage_key`)."""

    __tablename__ = "pack_inmobiliario_medios"

    id: Mapped[uuid.UUID] = _uuid_pk()
    inmueble_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    tipo: Mapped[str] = mapped_column(Text, nullable=False)  # foto | plano | video_url
    storage_key: Mapped[str] = mapped_column(Text, nullable=False)
    orden: Mapped[int] = mapped_column(Integer, default=0)
    es_portada: Mapped[bool] = mapped_column(Boolean, default=False)
    origen: Mapped[str] = mapped_column(Text, default="panel")
    custom: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Asesor(TenantMixin, Base):
    """Administrador del negocio (`tenant_user`) que atiende zonas y operaciones; su agenda es su `admin_id`."""

    __tablename__ = "pack_inmobiliario_asesores"

    id: Mapped[uuid.UUID] = _uuid_pk()
    admin_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    zonas: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUID(as_uuid=True)), default=list)
    operaciones: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    activo: Mapped[bool] = mapped_column(Boolean, default=True)
    orden_rotacion: Mapped[int] = mapped_column(Integer, default=0)
    ultimo_asignado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    custom: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Captacion(TenantMixin, Base):
    """Inmueble que un propietario ofrece, antes de ser inventario (HU-INMO-11). Aprobarla crea el inmueble en `borrador`."""

    __tablename__ = "pack_inmobiliario_captaciones"

    id: Mapped[uuid.UUID] = _uuid_pk()
    propietario_customer_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    canal: Mapped[str] = mapped_column(Text, default="panel")  # whatsapp | formulario | panel
    estado: Mapped[str] = mapped_column(Text, default="borrador")
    datos: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    fotos: Mapped[list[str]] = mapped_column(JSONB, default=list)  # storage_key bajo `<slug>/captaciones/<id>/`
    inmueble_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    validaciones: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    asesor_admin_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    motivo_rechazo: Mapped[str | None] = mapped_column(Text, default=None)
    idempotency_key: Mapped[str | None] = mapped_column(Text, default=None)
    revisada_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    custom: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


CATEGORIAS_POI = (
    "colegio",
    "universidad",
    "transporte_masivo",
    "supermercado",
    "parque",
    "hospital",
    "centro_comercial",
)
FUENTES_POI = ("osm", "negocio")


class Poi(TenantMixin, Base):
    """Punto de interés del negocio (HU-INMO-13). `geom` (geography Point) no se mapea: se escribe y se lee con SQL."""

    __tablename__ = "pack_inmobiliario_pois"

    id: Mapped[uuid.UUID] = _uuid_pk()
    categoria: Mapped[str] = mapped_column(Text, nullable=False)
    nombre: Mapped[str | None] = mapped_column(Text, default=None)  # sin nombre en OSM: NULL
    nombre_norm: Mapped[str] = mapped_column(Text, nullable=False)
    ciudad: Mapped[str | None] = mapped_column(Text, default=None)
    lat: Mapped[float] = mapped_column(Float, nullable=False)
    lng: Mapped[float] = mapped_column(Float, nullable=False)
    fuente: Mapped[str] = mapped_column(Text, nullable=False)  # osm | negocio
    fuente_id: Mapped[str] = mapped_column(Text, nullable=False)  # «node/123» en OSM
    refrescado_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    custom: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Cercania(TenantMixin, Base):
    """El POI más cercano de una categoría para un inmueble. Tabla derivada: sin `id` ni `deleted_at` (design.md)."""

    __tablename__ = "pack_inmobiliario_cercanias"

    inmueble_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    categoria: Mapped[str] = mapped_column(Text, primary_key=True)
    poi_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    distancia_m: Mapped[int | None] = mapped_column(Integer, default=None)
    conteo_radio: Mapped[int] = mapped_column(Integer, default=0)
    calculado_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


TIPOS_ZONA = ("barrio", "localidad", "municipio", "sector")
CONTEXTOS_ZONA = ("urbano", "suburbano", "rural")


class Zona(TenantMixin, Base):
    """Barrio, localidad o municipio del negocio (HU-INMO-12). `geom` y `centroide` (PostGIS) no se mapean: se escriben y
    se leen con SQL, como `geom` de inmuebles."""

    __tablename__ = "pack_inmobiliario_zonas"

    id: Mapped[uuid.UUID] = _uuid_pk()
    nombre: Mapped[str] = mapped_column(Text, nullable=False)
    nombre_norm: Mapped[str] = mapped_column(Text, nullable=False)
    alias: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)  # ya normalizados
    tipo: Mapped[str] = mapped_column(Text, nullable=False)
    contexto: Mapped[str] = mapped_column(Text, default="urbano")
    ciudad: Mapped[str | None] = mapped_column(Text, default=None)
    padre_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    fuente: Mapped[str] = mapped_column(Text, nullable=False)  # osm | negocio
    fuente_id: Mapped[str] = mapped_column(Text, nullable=False)
    refrescado_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    custom: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


TIPOS_OPORTUNIDAD = ("compra", "arriendo", "captacion")
# Orden del embudo (design.md «oportunidades»). Las dos últimas cierran y son terminales.
ETAPAS_OPORTUNIDAD = ("nuevo", "contactado", "visita", "oferta", "separado", "cerrado_ganado", "cerrado_perdido")
ETAPAS_CERRADAS = ("cerrado_ganado", "cerrado_perdido")
TIPOS_EVENTO_OPORTUNIDAD = ("creada", "etapa", "asignacion", "nota", "oferta")


class Oportunidad(TenantMixin, Base):
    """Pipeline comercial de la vertical (HU-INMO-20): un cliente con etapa y asesor. El lead es el `Customer` del core."""

    __tablename__ = "pack_inmobiliario_oportunidades"

    id: Mapped[uuid.UUID] = _uuid_pk()
    customer_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    tipo: Mapped[str] = mapped_column(Text, nullable=False)  # compra | arriendo | captacion
    etapa: Mapped[str] = mapped_column(Text, default="nuevo")  # solo `oportunidades.cambiar_etapa` la asigna
    inmueble_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    zona_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    asesor_admin_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    valor_estimado: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    motivo_perdida: Mapped[str | None] = mapped_column(Text, default=None)
    ultima_actividad_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # HU-INMO-22: cuándo se emitió el reenganche. Vale solo si es posterior a `ultima_actividad_at` (cada enfriamiento, una vez).
    reenganche_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    cerrada_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Geocache(TenantMixin, Base):
    """Respuesta del geocodificador, por negocio y con la consulta como HMAC (nunca el texto)."""

    __tablename__ = "pack_inmobiliario_geocache"

    id: Mapped[uuid.UUID] = _uuid_pk()
    consulta_hmac: Mapped[str] = mapped_column(Text, nullable=False)
    sesgo_ciudad: Mapped[str] = mapped_column(Text, default="")
    proveedor: Mapped[str] = mapped_column(Text, nullable=False)
    candidatos: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    expira_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class OportunidadEvento(TenantMixin, Base):
    """Historia append-only de una oportunidad. Solo se inserta; `detalle` es lo único que admite anonimización."""

    __tablename__ = "pack_inmobiliario_oportunidad_eventos"

    id: Mapped[uuid.UUID] = _uuid_pk()
    oportunidad_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    tipo: Mapped[str] = mapped_column(Text, nullable=False)
    etapa_antes: Mapped[str | None] = mapped_column(Text, default=None)
    etapa_despues: Mapped[str | None] = mapped_column(Text, default=None)
    asesor_antes: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    asesor_despues: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    detalle: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    dedupe_key: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


ESTADOS_CONTRATO = ("borrador", "vigente", "terminado")
ESTADOS_COBRO = ("sin_suscripcion", "al_dia", "pendiente", "en_mora")
ESTADOS_CARGO = ("pendiente", "pagado", "vencido")
USOS_CONTRATO = ("vivienda", "comercial")
REGLAS_INCREMENTO = ("ipc", "ipc_mas_puntos", "fijo_pct", "ninguno")
ESTADOS_AJUSTE = ("propuesto", "aprobado", "notificado", "aplicado", "descartado")


class Contrato(TenantMixin, Base):
    """Contrato de arriendo de un inmueble (HU-INMO-23). Al marcarse vigente nace su suscripción de plazo fijo (ADR-0160).

    `estado` solo lo cambia `contratos.py` (única puerta, vigilada por un test con AST) y `estado_cobro` solo los handlers
    del espejo. `suscripcion_id` es un UUID lógico a pack_subscriptions: sin FK, el pack no toca sus tablas."""

    __tablename__ = "pack_inmobiliario_contratos"

    id: Mapped[uuid.UUID] = _uuid_pk()
    inmueble_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    arrendatario_customer_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    canon: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    moneda: Mapped[str] = mapped_column(Text, default="COP")
    dia_pago: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    fecha_inicio: Mapped[date] = mapped_column(Date, nullable=False)
    fecha_fin: Mapped[date | None] = mapped_column(Date, default=None)
    estado: Mapped[str] = mapped_column(Text, default="borrador")
    suscripcion_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    referencia: Mapped[str | None] = mapped_column(Text, default=None)
    estado_cobro: Mapped[str] = mapped_column(Text, default="sin_suscripcion")
    # HU-INMO-24: uso (el tope legal solo aplica a vivienda), regla de incremento pactada y desde cuándo está en mora el cobro.
    uso: Mapped[str] = mapped_column(Text, default="vivienda")
    regla_incremento: Mapped[str] = mapped_column(Text, default="ipc")
    puntos_adicionales: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("0"))
    en_mora_desde: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    vigente_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    terminado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    creado_por: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ContratoCargo(TenantMixin, Base):
    """Espejo de un cargo del contrato, alimentado por los eventos de suscripciones (nunca se leen sus tablas)."""

    __tablename__ = "pack_inmobiliario_contrato_cargos"

    id: Mapped[uuid.UUID] = _uuid_pk()
    contrato_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    charge_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    periodo: Mapped[str] = mapped_column(Text, nullable=False)
    monto: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    moneda: Mapped[str] = mapped_column(Text, default="COP")
    vencimiento: Mapped[date | None] = mapped_column(Date, default=None)
    estado: Mapped[str] = mapped_column(Text, default="pendiente")
    pagado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

class AjusteCanon(TenantMixin, Base):
    """Propuesta de incremento anual del canon de un contrato (HU-INMO-24). El canon del contrato solo cambia al aplicarla,
    tras la aprobación y el aviso escrito al arrendatario (`ajustes.py` es la única puerta, vigilada con AST)."""

    __tablename__ = "pack_inmobiliario_ajustes_canon"

    id: Mapped[uuid.UUID] = _uuid_pk()
    contrato_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    canon_anterior: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    canon_nuevo: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    ipc_aplicado: Mapped[Decimal | None] = mapped_column(Numeric(6, 3), default=None)
    tope_calculado: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    fecha_efectiva: Mapped[date] = mapped_column(Date, nullable=False)
    estado: Mapped[str] = mapped_column(Text, default="propuesto")
    aprobado_por: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    aprobado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    notificado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    aplicado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Busqueda(TenantMixin, Base):
    """Una búsqueda del cliente (HU-INMO-14), append-only. `parametros` no lleva coordenada cruda ni texto libre.

    `customer_id`, `conversation_id` y `parametros` son lo único que admite anonimización (supresión por titular)."""

    __tablename__ = "pack_inmobiliario_busquedas"

    id: Mapped[uuid.UUID] = _uuid_pk()
    customer_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    parametros: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    relajaciones: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    total_resultados: Mapped[int] = mapped_column(Integer, nullable=False)
    latencia_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


OPERACIONES_CMA = ("venta", "arriendo")
CONFIANZAS_CMA = ("alta", "media", "baja")


class CmaCalculo(TenantMixin, Base):
    """Un cálculo de precio sugerido por comparables (HU-INMO-33), append-only. `informe_storage_key` es lo único que se
    actualiza después. `atributos_usados` es una foto del sujeto SIN dirección, coordenadas ni propietario."""

    __tablename__ = "pack_inmobiliario_cma_calculos"

    id: Mapped[uuid.UUID] = _uuid_pk()
    captacion_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    inmueble_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    operacion: Mapped[str] = mapped_column(Text, nullable=False)  # venta | arriendo
    parametros: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    atributos_usados: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    rango_bajo: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    rango_medio: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    rango_alto: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    n_comparables: Mapped[int] = mapped_column(Integer, nullable=False)
    dispersion: Mapped[Decimal | None] = mapped_column(Numeric(8, 4), default=None)
    confianza: Mapped[str | None] = mapped_column(Text, default=None)
    informe_storage_key: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CmaComparable(TenantMixin, Base):
    """Un inmueble que sustenta un cálculo, con su puntaje y sus ajustes. La FK compuesta lo ata al negocio."""

    __tablename__ = "pack_inmobiliario_cma_comparables"

    id: Mapped[uuid.UUID] = _uuid_pk()
    cma_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    inmueble_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    puntaje: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    ajustes: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


FEEDBACKS = ("me_interesa", "no_me_interesa", "visita")


class Recomendacion(TenantMixin, Base):
    """Un inmueble mostrado en una búsqueda (HU-INMO-15), con su puntaje, las razones del servidor y la reacción del cliente.

    Solo `feedback`, `motivo` y `feedback_at` cambian después de crearla (trigger de 0010); nunca se borra. `motivo` es texto
    libre del cliente: la supresión por titular lo anula."""

    __tablename__ = "pack_inmobiliario_recomendaciones"

    id: Mapped[uuid.UUID] = _uuid_pk()
    busqueda_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    inmueble_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    posicion: Mapped[int] = mapped_column(Integer, nullable=False)
    score: Mapped[Decimal] = mapped_column(Numeric(5, 4), nullable=False)
    explicacion: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    feedback: Mapped[str | None] = mapped_column(Text, default=None)  # me_interesa | no_me_interesa | visita
    motivo: Mapped[str | None] = mapped_column(Text, default=None)
    feedback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


ESTADOS_PERFIL = ("activo", "pausado", "cerrado")


class PerfilBusqueda(TenantMixin, Base):
    """Lo que un cliente busca, persistente entre conversaciones (HU-INMO-16). Un perfil ACTIVO por cliente y operación.

    Nunca guarda la coordenada del cliente: solo la zona o la celda gruesa (2 decimales) y el nombre del lugar si es público.
    `implicitas` son pesos que el servidor aprendió del feedback (atributo → peso, con tope). La supresión por titular lo retira."""

    __tablename__ = "pack_inmobiliario_perfiles_busqueda"

    id: Mapped[uuid.UUID] = _uuid_pk()
    customer_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    operacion: Mapped[str] = mapped_column(Text, nullable=False)  # venta | arriendo
    tipos: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    precio_min: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    precio_max: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    habitaciones_min: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    banos_min: Mapped[Decimal | None] = mapped_column(Numeric(4, 1), default=None)
    area_min: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), default=None)
    area_max: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), default=None)
    caracteristicas_req: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    caracteristicas_des: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    indispensables: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    zonas: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUID(as_uuid=True)), default=list)
    celda_lat: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), default=None)
    celda_lng: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), default=None)
    lugar_nombre: Mapped[str | None] = mapped_column(Text, default=None)
    lugar_fuente: Mapped[str | None] = mapped_column(Text, default=None)
    radio_m: Mapped[int | None] = mapped_column(Integer, default=None)
    radio_min_m: Mapped[int | None] = mapped_column(Integer, default=None)
    cercanias: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    implicitas: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    alertas_activas: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # HU-INMO-22: hasta cuándo se cruzó este perfil con los inmuebles publicados (marca de agua de la alerta); NULL = nunca.
    alertas_revisadas_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    estado: Mapped[str] = mapped_column(Text, nullable=False, default="activo")
    ultima_busqueda_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


ESTADOS_VISITA = ("agendada", "reprogramada", "cancelada", "realizada", "no_asistio")
ESTADOS_VISITA_ACTIVA = ("agendada", "reprogramada")


class Visita(TenantMixin, Base):
    """La visita de un cliente a un inmueble con el asesor que lo lleva (HU-INMO-19).

    La cita vive en pack-calendar: aquí solo el vínculo (`reserva_ref`, la referencia local con que se reservó, y `reserva_id`,
    el id de la cita). Una visita ACTIVA (agendada o reprogramada) por cliente e inmueble. Sin texto libre ni dirección: la
    dirección exacta se lee del inmueble y solo se anota que se reveló."""

    __tablename__ = "pack_inmobiliario_visitas"

    id: Mapped[uuid.UUID] = _uuid_pk()
    inmueble_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    customer_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    asesor_admin_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    reserva_ref: Mapped[str] = mapped_column(Text, nullable=False)
    reserva_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    inicio: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    fin: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    estado: Mapped[str] = mapped_column(Text, nullable=False, default="agendada")
    direccion_revelada_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    calificacion: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    interes_post: Mapped[str | None] = mapped_column(Text, default=None)
    oportunidad_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    # HU-INMO-21: cuándo se marcó realizada / no asistió, la encuesta ya emitida y el ofrecimiento de reprogramar (una vez).
    resultado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    encuesta_enviada_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    reprogramacion_ofrecida_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class PrecioHistorial(TenantMixin, Base):
    """Cambio de precio de un inmueble publicado (HU-INMO-39), append-only. Lo escribe SOLO el trigger de los inmuebles
    (`SECURITY DEFINER`, migración 0017): el runtime únicamente lee."""

    __tablename__ = "pack_inmobiliario_precio_historial"

    id: Mapped[uuid.UUID] = _uuid_pk()
    inmueble_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    campo: Mapped[str] = mapped_column(Text, nullable=False)  # precio_venta | canon_mensual
    valor_anterior: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    valor_nuevo: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    cambiado_por: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
