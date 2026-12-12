"""Captaciones por validar (HU-INMO-11, ADR-0156).

Una captación es el inmueble que un propietario ofrece. La crea el asistente (HU-INMO-18) o el asesor desde el panel; el
asesor la revisa —ubicación en el mapa, fotos, posibles duplicados— y la **aprueba** (nace el inmueble en `borrador` con
sus fotos y se emite `inmobiliario.captacion_aprobada`) o la **rechaza** con un motivo. Aprobar y rechazar son acciones
humanas del panel: el asistente no las ve (design.md «Herramientas»).

Todo corre dentro de un `tenant_scope()` y bajo RLS; además cada consulta filtra por `tenant_id`. Las fotos viven en
`<slug>/captaciones/<id>/` y, al aprobar, se COPIAN a `<slug>/inmuebles/<inmueble_id>/` (el validador de medios exige esa
carpeta, así una key de otro negocio nunca se sirve con una URL firmada de este).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from core import almacenamiento
from core.almacenamiento.perfiles import StorageInvalido
from core.db.session import get_owned, get_session
from core.events.outbox import emit_domain
from core.shared.logger import get_logger
from pack_inmobiliario import inventario
from pack_inmobiliario.inventario import (
    InventarioError,
    _tenant,
    _validar_administrador,
    _validar_cliente,
)
from pack_inmobiliario.models import ESTADOS_CAPTACION, Captacion, Inmueble, Medio

log = get_logger(__name__)

EVENTO_APROBADA = "inmobiliario.captacion_aprobada"
EVENTO_RECHAZADA = "inmobiliario.captacion_rechazada"
DISTANCIA_DUPLICADO_M = 30.0
ESTADOS_POR_VALIDAR = ("enviada", "en_validacion")
# Campos de `datos` que pasan al inmueble (la captación nunca fija estado, publicación ni ids).
_CAMPOS_DATOS = inventario._CAMPOS_EDITABLES - {
    "codigo",
    "propietario_customer_id",
    "asesor_admin_id",
    "custom",
    "precio_cierre",  # el cierre real es del inmueble, no de lo que el propietario ofrece
    "cerrado_at",
}


async def _viva(session: Any, captacion_id: uuid.UUID, *, bloquear: bool = False) -> Captacion:
    """La captación viva del negocio. Con `bloquear`, `FOR UPDATE`: aprobar o rechazar dos veces a la vez se serializa."""
    if bloquear:
        captacion = (
            await session.execute(
                select(Captacion).where(Captacion.tenant_id == _tenant(), Captacion.id == captacion_id).with_for_update()
            )
        ).scalar_one_or_none()
    else:
        captacion = await get_owned(session, Captacion, captacion_id)
    if captacion is None or captacion.deleted_at is not None:
        raise InventarioError("captacion_inexistente", "La captación no existe en este negocio.")
    return captacion


async def crear_captacion(
    datos: dict[str, Any],
    *,
    propietario_customer_id: uuid.UUID | None = None,
    canal: str = "panel",
    actor_admin_id: uuid.UUID | None = None,
    enviar: bool = True,
) -> uuid.UUID:
    """Alta de una captación; desde el panel nace `enviada` (el asesor ya la tiene en la mano)."""
    ajenos = set(datos) - _CAMPOS_DATOS
    if ajenos:
        raise InventarioError("campo_no_editable", f"Campos que no se pueden fijar: {sorted(ajenos)}.")
    async with get_session() as session:
        if propietario_customer_id is not None:
            await _validar_cliente(session, propietario_customer_id)
        if actor_admin_id is not None:
            await _validar_administrador(session, actor_admin_id)
        captacion = Captacion(
            datos=datos,
            propietario_customer_id=propietario_customer_id,
            canal=canal,
            estado="enviada" if enviar else "borrador",
            asesor_admin_id=actor_admin_id if canal == "panel" else None,
        )
        session.add(captacion)
        try:
            await session.flush()
        except IntegrityError as exc:
            raise InventarioError("conflicto", "El propietario ya tiene una captación en borrador.") from exc
        return captacion.id


async def agregar_foto(captacion_id: uuid.UUID, *, contenido: bytes, mimetype: str | None, nombre: str | None) -> str:
    """Guarda la foto bajo `<slug>/captaciones/<id>/` y la anota en la captación."""
    async with get_session() as session:
        captacion = await _viva(session, captacion_id)
        if captacion.estado in ("aprobada", "rechazada"):
            raise InventarioError("captacion_cerrada", "La captación ya fue resuelta.")
        slug = await _slug(session)
        try:
            ref = almacenamiento.guardar(
                "captacion", contenido, mimetype=mimetype, tenant_slug=slug, subcarpeta=str(captacion_id), nombre=nombre
            )
        except StorageInvalido as exc:
            raise InventarioError(exc.codigo, str(exc)) from exc
        captacion.fotos = [*captacion.fotos, ref.key]
        return ref.key


async def _slug(session: Any) -> str:
    slug = (await session.execute(text("select slug from tenants where id = :t"), {"t": _tenant()})).scalar_one_or_none()
    if not slug:
        raise InventarioError("negocio_inexistente", "No se encontró el negocio.")
    return str(slug)


async def posibles_duplicados(
    session: Any, datos: dict[str, Any], *, distancia_m: float = DISTANCIA_DUPLICADO_M
) -> list[dict[str, Any]]:
    """Inmuebles del MISMO negocio y del mismo tipo (si la captación lo trae) a ≤ `distancia_m` del punto de la captación
    (PostGIS, `ST_DWithin` sobre `geography`). La distancia sale de la configuración del negocio (`distancia_duplicado_m`)."""
    lat, lng = datos.get("lat"), datos.get("lng")
    if lat is None or lng is None:
        return []
    filas = (
        await session.execute(
            text(
                """
                SELECT id, codigo, titulo,
                       ST_Distance(geom, ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography) AS metros
                FROM pack_inmobiliario_inmuebles
                WHERE tenant_id = :t AND deleted_at IS NULL AND geom IS NOT NULL
                  AND ST_DWithin(geom, ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography, :m)
                  AND (CAST(:tipo AS text) IS NULL OR tipo = CAST(:tipo AS text))
                ORDER BY metros LIMIT 5
                """
            ),
            {"t": _tenant(), "lat": float(lat), "lng": float(lng), "m": float(distancia_m), "tipo": datos.get("tipo")},
        )
    ).all()
    return [{"inmueble_id": str(f.id), "codigo": f.codigo, "titulo": f.titulo, "metros": round(float(f.metros))} for f in filas]


async def validaciones_de(captacion_id: uuid.UUID) -> dict[str, Any]:
    """Lo que el asesor revisa antes de aprobar: ubicación, fotos y posibles duplicados."""
    from pack_inmobiliario.config import config_del_negocio

    distancia_m = (await config_del_negocio()).distancia_duplicado_m
    async with get_session() as session:
        captacion = await _viva(session, captacion_id)
        duplicados = await posibles_duplicados(session, captacion.datos, distancia_m=distancia_m)
        return {
            "ubicacion": captacion.datos.get("lat") is not None and captacion.datos.get("lng") is not None,
            "fotos": len(captacion.fotos),
            "duplicados": duplicados,
        }


async def buscar_captaciones(
    *,
    estado: str | None = None,
    asesor_admin_id: uuid.UUID | None = None,
    limite: int = 20,
    desplazamiento: int = 0,
) -> tuple[list[Captacion], int]:
    donde: list[Any] = [Captacion.tenant_id == _tenant(), Captacion.deleted_at.is_(None)]
    if estado == "por_validar":
        donde.append(Captacion.estado.in_(ESTADOS_POR_VALIDAR))
    elif estado:
        if estado not in ESTADOS_CAPTACION:
            raise InventarioError("estado_invalido", f"Estado inválido: {estado}.")
        donde.append(Captacion.estado == estado)
    if asesor_admin_id:
        # El asesor ve las captaciones suyas y las que aún no tienen asesor asignado.
        donde.append((Captacion.asesor_admin_id == asesor_admin_id) | Captacion.asesor_admin_id.is_(None))
    async with get_session() as session:
        total = (await session.execute(select(func.count()).select_from(Captacion).where(*donde))).scalar_one()
        filas = (
            await session.execute(
                select(Captacion)
                .where(*donde)
                .order_by(Captacion.created_at.desc())
                .limit(min(max(limite, 1), 100))
                .offset(max(desplazamiento, 0))
            )
        ).scalars()
        return list(filas), int(total)


async def obtener_captacion(captacion_id: uuid.UUID) -> Captacion:
    async with get_session() as session:
        return await _viva(session, captacion_id)


async def _codigo_nuevo(session: Any) -> str:
    """`CAP-0001`… el siguiente libre del negocio (el único `(tenant_id, codigo)` lo garantiza la BD)."""
    maximo = (
        await session.execute(
            text(
                "SELECT coalesce(max(substring(codigo from '^CAP-([0-9]+)$')::int), 0) FROM pack_inmobiliario_inmuebles "
                "WHERE tenant_id = :t"
            ),
            {"t": _tenant()},
        )
    ).scalar_one()
    return f"CAP-{int(maximo) + 1:04d}"


async def aprobar(
    captacion_id: uuid.UUID, *, actor_admin_id: uuid.UUID | None = None, config: Any = None
) -> uuid.UUID:
    """Crea el inmueble en `borrador` con los datos y las fotos de la captación y emite `captacion_aprobada`.

    Idempotente: aprobar una captación ya aprobada devuelve su inmueble sin crear otro."""
    cfg = await inventario._config(config)
    async with get_session() as session:
        captacion = await _viva(session, captacion_id, bloquear=True)
        if captacion.estado == "aprobada" and captacion.inmueble_id is not None:
            return captacion.inmueble_id
        if captacion.estado not in ESTADOS_POR_VALIDAR:
            raise InventarioError("estado_invalido", "Solo se aprueba una captación enviada o en validación.")
        if actor_admin_id is not None:
            await _validar_administrador(session, actor_admin_id)
        if captacion.propietario_customer_id is not None:
            await _validar_cliente(session, captacion.propietario_customer_id)
        if captacion.asesor_admin_id is not None:
            await _validar_administrador(session, captacion.asesor_admin_id)
        datos = {k: v for k, v in captacion.datos.items() if k in _CAMPOS_DATOS and v is not None}
        for obligatorio in ("operacion", "tipo"):
            if not datos.get(obligatorio):
                raise InventarioError("dato_obligatorio", f"Falta {obligatorio} para crear el inmueble.")
        await inventario._validar_datos(session, datos, cfg)
        datos.setdefault("moneda", cfg.moneda)
        if cfg.ciudad_por_defecto and not datos.get("ciudad"):
            datos["ciudad"] = cfg.ciudad_por_defecto
        if datos.get("lat") is not None:
            datos.setdefault("ubicacion_fuente", "panel")
        inmueble = Inmueble(
            **datos,
            codigo=await _codigo_nuevo(session),
            estado_comercial="borrador",
            propietario_customer_id=captacion.propietario_customer_id,
            asesor_admin_id=captacion.asesor_admin_id or actor_admin_id,
            captacion_id=captacion.id,
            actualizado_por=actor_admin_id,
        )
        session.add(inmueble)
        try:
            await session.flush()
        except IntegrityError as exc:
            raise inventario._traducir(exc) from exc
        slug = await _slug(session)
        await _copiar_fotos(session, slug, captacion, inmueble.id)
        captacion.estado = "aprobada"
        captacion.inmueble_id = inmueble.id
        captacion.revisada_at = datetime.now(UTC)
        captacion.asesor_admin_id = captacion.asesor_admin_id or actor_admin_id
        captacion.validaciones = {**captacion.validaciones, "aprobada_por": str(actor_admin_id) if actor_admin_id else None}
        inmueble_id = inmueble.id
        # Outbox (ADR-0107): el evento sale con el commit del cambio de estado; si el proceso muere no se pierde.
        await emit_domain(
            session,
            tenant_id=_tenant(),
            topic=EVENTO_APROBADA,
            dedupe_key=f"{EVENTO_APROBADA}:{captacion_id}",
            payload={"captacion_id": str(captacion_id), "inmueble_id": str(inmueble_id)},
        )
    return inmueble_id


async def _copiar_fotos(session: Any, slug: str, captacion: Captacion, inmueble_id: uuid.UUID) -> None:
    carpeta = almacenamiento.carpeta_de("captacion", slug)
    for orden, key in enumerate(captacion.fotos):
        origen = almacenamiento.abrir(key, dentro_de=carpeta)
        if origen is None:
            log.warning("captacion_foto_ausente", captacion_id=str(captacion.id), orden=orden)
            continue
        ref = almacenamiento.guardar(
            "inmueble", origen.read_bytes(), mimetype=None, tenant_slug=slug, subcarpeta=str(inmueble_id), nombre=origen.name
        )
        await _anotar_medio(session, inmueble_id, ref.key, orden)


async def _anotar_medio(session: Any, inmueble_id: uuid.UUID, key: str, orden: int) -> None:
    session.add(Medio(inmueble_id=inmueble_id, tipo="foto", storage_key=key, orden=orden, es_portada=orden == 0, origen="captacion"))
    await session.flush()


async def rechazar(captacion_id: uuid.UUID, motivo: str, *, actor_admin_id: uuid.UUID | None = None) -> None:
    motivo = (motivo or "").strip()
    if not motivo:
        raise InventarioError("motivo_obligatorio", "Escribe el motivo del rechazo.")
    async with get_session() as session:
        captacion = await _viva(session, captacion_id, bloquear=True)
        if captacion.estado == "rechazada":
            return
        if captacion.estado not in ESTADOS_POR_VALIDAR:
            raise InventarioError("estado_invalido", "Solo se rechaza una captación enviada o en validación.")
        if actor_admin_id is not None:
            await _validar_administrador(session, actor_admin_id)
        captacion.estado = "rechazada"
        captacion.motivo_rechazo = motivo[:500]
        captacion.revisada_at = datetime.now(UTC)
        captacion.asesor_admin_id = captacion.asesor_admin_id or actor_admin_id
        await emit_domain(
            session,
            tenant_id=_tenant(),
            topic=EVENTO_RECHAZADA,
            dedupe_key=f"{EVENTO_RECHAZADA}:{captacion_id}",
            payload={"captacion_id": str(captacion_id)},
        )
