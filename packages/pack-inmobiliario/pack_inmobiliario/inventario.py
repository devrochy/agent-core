"""Servicio del inventario (HU-INMO-10): altas, cambios de estado y consultas de inmuebles, asesores y medios.

Todo corre dentro de un `tenant_scope()` y bajo RLS; además cada consulta filtra por `tenant_id` y `deleted_at IS NULL`
(defensa en profundidad, ADR-0012). Las FK hacia el core son lógicas y se validan AQUÍ al escribir (design.md «Reglas
comunes»): el cliente con `get_owned` y el administrador contra `tenant_user` del negocio. Nada se borra: `retirar`
marca `estado_comercial = 'retirado'`.

El servicio no lee `os.environ` ni la configuración global: la configuración del negocio llega como argumento (o se carga
con `plugin_manager.load_config`).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import Customer, TenantUser
from core.db.session import get_owned, get_session
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.models import (
    ESTADOS_COMERCIALES,
    OPERACIONES,
    OPERACIONES_ASESOR,
    Asesor,
    Inmueble,
    Medio,
)

PLUGIN_ID = "pack_inmobiliario"


# Campos que un alta o una edición puede traer (el resto de las columnas las fija el servicio).
_CAMPOS_EDITABLES = frozenset(
    {
        "codigo",
        "operacion",
        "tipo",
        "estado_fisico",
        "precio_venta",
        "canon_mensual",
        "valor_administracion",
        "moneda",
        "habitaciones",
        "banos",
        "area_construida_m2",
        "area_privada_m2",
        "area_lote_m2",
        "estrato",
        "parqueaderos",
        "piso",
        "antiguedad_anios",
        "caracteristicas",
        "titulo",
        "descripcion",
        "direccion",
        "barrio_texto",
        "ciudad",
        "lat",
        "lng",
        "ubicacion_fuente",
        "ubicacion_precision",
        "propietario_customer_id",
        "asesor_admin_id",
        "custom",
    }
)
_CON_PRECIO = ("publicado", "reservado", "arrendado", "vendido")


class InventarioError(ValueError):
    """Error de negocio del inventario. `codigo` es estable (el panel lo traduce); el mensaje va en español."""

    def __init__(self, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.codigo = codigo


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


async def _config(config: InmobiliarioConfig | None) -> InmobiliarioConfig:
    if config is not None:
        return config
    from core.plugin_manager import plugin_manager

    cargada = await plugin_manager.load_config(PLUGIN_ID)
    return cargada if isinstance(cargada, InmobiliarioConfig) else InmobiliarioConfig()


async def _validar_administrador(session: AsyncSession, admin_id: uuid.UUID) -> None:
    """El administrador tiene que pertenecer al negocio (`tenant_user` no lleva RLS: se filtra a mano)."""
    existe = (
        await session.execute(
            select(TenantUser.id).where(TenantUser.tenant_id == _tenant(), TenantUser.admin_id == admin_id)
        )
    ).first()
    if existe is None:
        raise InventarioError("administrador_ajeno", "El administrador no pertenece a este negocio.")


async def _validar_actor(session: AsyncSession, actor_admin_id: uuid.UUID | None) -> None:
    if actor_admin_id is not None:
        await _validar_administrador(session, actor_admin_id)


async def _validar_cliente(session: AsyncSession, customer_id: uuid.UUID) -> None:
    cliente = await get_owned(session, Customer, customer_id)
    if cliente is None or cliente.deleted_at is not None:
        raise InventarioError("cliente_inexistente", "El cliente no existe en este negocio.")


async def _validar_datos(session: AsyncSession, datos: dict[str, Any], config: InmobiliarioConfig) -> None:
    if datos.get("operacion") is not None and datos["operacion"] not in OPERACIONES:
        raise InventarioError("operacion_invalida", f"Operación inválida: {datos['operacion']}.")
    if datos.get("tipo") is not None and datos["tipo"] not in config.tipos_inmueble:
        raise InventarioError("tipo_invalido", f"El tipo «{datos['tipo']}» no está en los tipos del negocio.")
    desconocidas = set(datos.get("caracteristicas") or []) - set(config.caracteristicas)
    if desconocidas:
        raise InventarioError("caracteristica_invalida", f"Características fuera del vocabulario: {sorted(desconocidas)}.")
    if datos.get("asesor_admin_id") is not None:
        await _validar_administrador(session, datos["asesor_admin_id"])
    if datos.get("propietario_customer_id") is not None:
        await _validar_cliente(session, datos["propietario_customer_id"])


def _limpiar(datos: dict[str, Any]) -> dict[str, Any]:
    ajenos = set(datos) - _CAMPOS_EDITABLES
    if ajenos:
        # Un tenant_id, un id o un estado en el cuerpo nunca se acepta: se dice, no se ignora en silencio.
        raise InventarioError("campo_no_editable", f"Campos que no se pueden fijar: {sorted(ajenos)}.")
    return dict(datos)


async def crear_inmueble(
    datos: dict[str, Any],
    *,
    actor_admin_id: uuid.UUID | None = None,
    config: InmobiliarioConfig | None = None,
) -> uuid.UUID:
    """Alta en `borrador`. Publicar es una transición aparte (`cambiar_estado`)."""
    config = await _config(config)
    valores = _limpiar(datos)
    for obligatorio in ("codigo", "operacion", "tipo"):
        if not valores.get(obligatorio):
            raise InventarioError("dato_obligatorio", f"Falta {obligatorio}.")
    valores.setdefault("moneda", config.moneda)
    if config.ciudad_por_defecto and not valores.get("ciudad"):
        valores["ciudad"] = config.ciudad_por_defecto
    async with get_session() as session:
        await _validar_datos(session, valores, config)
        await _validar_actor(session, actor_admin_id)
        inmueble = Inmueble(**valores, estado_comercial="borrador", actualizado_por=actor_admin_id)
        session.add(inmueble)
        try:
            await session.flush()
        except IntegrityError as exc:
            raise _traducir(exc) from exc
        return inmueble.id


async def actualizar_inmueble(
    inmueble_id: uuid.UUID,
    cambios: dict[str, Any],
    *,
    actor_admin_id: uuid.UUID | None = None,
    config: InmobiliarioConfig | None = None,
) -> None:
    config = await _config(config)
    valores = _limpiar(cambios)
    async with get_session() as session:
        inmueble = await _vivo(session, inmueble_id)
        await _validar_datos(session, valores, config)
        await _validar_actor(session, actor_admin_id)
        for campo, valor in valores.items():
            setattr(inmueble, campo, valor)
        inmueble.actualizado_por = actor_admin_id
        try:
            await session.flush()
        except IntegrityError as exc:
            raise _traducir(exc) from exc


async def cambiar_estado(
    inmueble_id: uuid.UUID, estado: str, *, actor_admin_id: uuid.UUID | None = None
) -> None:
    """Transición del `estado_comercial`. Publicar sin el precio de la operación lo rechaza el CHECK de la BD."""
    if estado not in ESTADOS_COMERCIALES:
        raise InventarioError("estado_invalido", f"Estado inválido: {estado}.")
    async with get_session() as session:
        inmueble = await _vivo(session, inmueble_id)
        await _validar_actor(session, actor_admin_id)
        inmueble.estado_comercial = estado
        inmueble.actualizado_por = actor_admin_id
        if estado == "publicado" and inmueble.publicado_at is None:
            inmueble.publicado_at = datetime.now(UTC)
        try:
            await session.flush()
        except IntegrityError as exc:
            raise _traducir(exc) from exc


async def retirar_inmueble(inmueble_id: uuid.UUID, *, actor_admin_id: uuid.UUID | None = None) -> None:
    """Retirar no es borrar: queda `retirado` y visible para el historial y los comparables (HU-INMO-33/39)."""
    async with get_session() as session:
        inmueble = await _vivo(session, inmueble_id)
        await _validar_actor(session, actor_admin_id)
        inmueble.estado_comercial = "retirado"
        inmueble.actualizado_por = actor_admin_id


async def _vivo(session: AsyncSession, inmueble_id: uuid.UUID) -> Inmueble:
    inmueble = await get_owned(session, Inmueble, inmueble_id)
    if inmueble is None or inmueble.deleted_at is not None:
        raise InventarioError("inmueble_inexistente", "El inmueble no existe en este negocio.")
    return inmueble


def _traducir(exc: IntegrityError) -> InventarioError:
    texto = str(exc.orig)
    if "ck_inmuebles_precio_coherente" in texto:
        return InventarioError(
            "precio_incoherente", "El inmueble no puede ofrecerse sin el precio que exige su operación."
        )
    if "uq_pack_inmobiliario_inmuebles_codigo" in texto:
        return InventarioError("codigo_duplicado", "Ya existe un inmueble con ese código.")
    if "ck_inmuebles_" in texto:
        return InventarioError("dato_invalido", "Los datos del inmueble no cumplen las reglas de coherencia.")
    return InventarioError("conflicto", "No se pudo guardar el inmueble.")


async def listar_inmuebles(
    *,
    operacion: str | None = None,
    estado: str | None = None,
    tipo: str | None = None,
    asesor_admin_id: uuid.UUID | None = None,
    limite: int = 50,
    desplazamiento: int = 0,
) -> list[Inmueble]:
    consulta = select(Inmueble).where(Inmueble.tenant_id == _tenant(), Inmueble.deleted_at.is_(None))
    if operacion:
        consulta = consulta.where(Inmueble.operacion == operacion)
    if estado:
        consulta = consulta.where(Inmueble.estado_comercial == estado)
    else:
        consulta = consulta.where(Inmueble.estado_comercial != "retirado")
    if tipo:
        consulta = consulta.where(Inmueble.tipo == tipo)
    if asesor_admin_id:
        consulta = consulta.where(Inmueble.asesor_admin_id == asesor_admin_id)
    consulta = consulta.order_by(Inmueble.codigo).limit(min(max(limite, 1), 200)).offset(max(desplazamiento, 0))
    async with get_session() as session:
        return list((await session.execute(consulta)).scalars())


async def registrar_asesor(
    admin_id: uuid.UUID,
    *,
    zonas: Sequence[uuid.UUID] = (),
    operaciones: Iterable[str] = ("venta", "arriendo"),
    orden_rotacion: int = 0,
) -> uuid.UUID:
    """Alta idempotente por `(negocio, admin_id)`: la misma persona puede ser asesor en otra inmobiliaria."""
    operaciones = list(operaciones)
    if set(operaciones) - set(OPERACIONES_ASESOR):
        raise InventarioError("operacion_invalida", "Operaciones de asesor inválidas.")
    async with get_session() as session:
        await _validar_administrador(session, admin_id)
        existente = (
            await session.execute(
                select(Asesor).where(
                    Asesor.tenant_id == _tenant(), Asesor.admin_id == admin_id, Asesor.deleted_at.is_(None)
                )
            )
        ).scalar_one_or_none()
        if existente is not None:
            existente.zonas = list(zonas)
            existente.operaciones = operaciones
            existente.orden_rotacion = orden_rotacion
            existente.activo = True
            return existente.id
        asesor = Asesor(admin_id=admin_id, zonas=list(zonas), operaciones=operaciones, orden_rotacion=orden_rotacion)
        session.add(asesor)
        await session.flush()
        return asesor.id


async def listar_asesores(*, solo_activos: bool = True) -> list[Asesor]:
    consulta = select(Asesor).where(Asesor.tenant_id == _tenant(), Asesor.deleted_at.is_(None))
    if solo_activos:
        consulta = consulta.where(Asesor.activo.is_(True))
    async with get_session() as session:
        return list((await session.execute(consulta.order_by(Asesor.orden_rotacion, Asesor.created_at))).scalars())


async def _validar_archivo_del_negocio(session: AsyncSession, storage_key: str, inmueble_id: uuid.UUID) -> None:
    """El archivo tiene que vivir en la carpeta del inmueble de ESTE negocio (`<slug>/inmuebles/<id>/…`, ADR-0156 §10):
    así una key de otro negocio nunca se sirve con una URL firmada de este."""
    from sqlalchemy import text

    from core.almacenamiento import key_limpia

    slug = (await session.execute(text("select slug from tenants where id = :t"), {"t": _tenant()})).scalar_one_or_none()
    if not slug or not key_limpia(storage_key) or not storage_key.startswith(f"{slug}/inmuebles/{inmueble_id}/"):
        raise InventarioError("archivo_ajeno", "El archivo no pertenece a la carpeta de este inmueble.")


async def agregar_medio(
    inmueble_id: uuid.UUID,
    *,
    tipo: str,
    storage_key: str,
    orden: int = 0,
    es_portada: bool = False,
    origen: str = "panel",
) -> uuid.UUID:
    async with get_session() as session:
        await _vivo(session, inmueble_id)
        if tipo == "video_url":
            # Es una URL externa, nunca una key de archivo: solo https, para que no pueda ser la key de otro negocio.
            if not storage_key.startswith("https://") or any(c.isspace() for c in storage_key):
                raise InventarioError("video_invalido", "La URL del video debe empezar por https://.")
        else:
            await _validar_archivo_del_negocio(session, storage_key, inmueble_id)
        medio = Medio(
            inmueble_id=inmueble_id, tipo=tipo, storage_key=storage_key, orden=orden, es_portada=es_portada, origen=origen
        )
        session.add(medio)
        try:
            await session.flush()
        except IntegrityError as exc:
            raise InventarioError("medio_invalido", "El medio no cumple las reglas (tipo o portada repetida).") from exc
        return medio.id
