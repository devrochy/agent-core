"""Borrador, versiones, publicación, pausa y retiro de la tienda (HU-TDA-01, ADR-0235 §1-3).

- **Guardar crea una versión nueva**; ninguna se edita. Así `version_id` identifica exactamente lo que el dueño vio en
  la vista previa, y volver atrás es publicar una anterior.
- Toda escritura bloquea la tienda y exige el `lock_version` que leyó quien edita: dos personas a la vez no se pisan.
- El derecho a la tienda (plan desde Basic y suscripción al día) se comprueba al publicar y al reanudar, y lo revisa el
  cron: a los 30 días sin derecho la tienda se retira, sin perder la configuración, y vuelve sola al recuperarlo.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from core.billing.features_del_plan import exigir_tienda, tienda_del_negocio
from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import tenant_slug
from pack_commerce.models import Storefront, StorefrontVersion

from . import asistente, direccion, logo
from .configuracion import ColorPropuesto, ConfigTienda, leer, para_guardar, revisar_contraste

log = get_logger(__name__)

GRACIA = timedelta(days=30)


class TiendaError(Exception):
    """Una regla de la tienda que no se cumple. La API la traduce con `status` y `code`."""

    def __init__(self, status: int, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        super().__init__(message)


class ContrasteInsuficiente(Exception):
    def __init__(self, colores: list[ColorPropuesto]) -> None:
        self.colores = colores
        super().__init__("contraste insuficiente")


@dataclass(frozen=True)
class EstadoTienda:
    tienda: Storefront | None
    borrador: StorefrontVersion | None = None
    publicada: StorefrontVersion | None = None
    subdominio: str | None = None
    sitios_del_chat: tuple[str, ...] = ()  # los que este cambio agregó a los permitidos del chat web


def _cambio() -> TiendaError:
    return TiendaError(409, "tienda_cambio", "Otra persona cambió la tienda. Actualiza la página y vuelve a intentarlo.")


# ------------------------------------------------------------------ lectura
async def _tienda(session: Any, tenant_id: uuid.UUID, *, bloquear: bool = False) -> Storefront | None:
    consulta = select(Storefront).where(Storefront.tenant_id == tenant_id, Storefront.deleted_at.is_(None))
    if bloquear:
        consulta = consulta.with_for_update()
    return (await session.execute(consulta)).scalar_one_or_none()


async def _version(
    session: Any, tenant_id: uuid.UUID, storefront_id: uuid.UUID, version_id: uuid.UUID | None
) -> StorefrontVersion | None:
    if version_id is None:
        return None
    return (
        await session.execute(
            select(StorefrontVersion).where(
                StorefrontVersion.tenant_id == tenant_id,
                StorefrontVersion.storefront_id == storefront_id,
                StorefrontVersion.id == version_id,
                StorefrontVersion.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def _estado(session: Any, tenant_id: uuid.UUID, tienda: Storefront | None) -> EstadoTienda:
    if tienda is None:
        return EstadoTienda(None)
    vigente = await direccion.vigente(session, tenant_id, tienda.id)
    return EstadoTienda(
        tienda,
        borrador=await _version(session, tenant_id, tienda.id, tienda.draft_version_id),
        publicada=await _version(session, tenant_id, tienda.id, tienda.published_version_id),
        subdominio=vigente.name if vigente else None,
    )


async def estado(tenant_id: uuid.UUID) -> EstadoTienda:
    async with get_session() as session:
        return await _estado(session, tenant_id, await _tienda(session, tenant_id))


def con_asistente(estado: EstadoTienda) -> bool:
    """La versión publicada tiene encendido el botón del chat."""
    if estado.publicada is None:
        return False
    a = leer(estado.publicada.config, estado.publicada.schema_version).asistente
    return a is not None and a.activo


async def url_del_chat(tenant_id: uuid.UUID, estado: EstadoTienda) -> str | None:
    """La página del chat de la tienda publicada, o `None` si no tiene asistente o el chat no respondería."""
    if not estado.subdominio or not con_asistente(estado):
        return None
    from core.billing.enforcement import is_tenant_operational

    async with get_session() as session:
        url = await asistente.url_del_chat(session, tenant_id, estado.subdominio)
    # Con la sesión ya cerrada: esta consulta abre las suyas y la ruta es pública. En mora la vitrina sigue abierta
    # (D-SPEC-63-5), pero los mensajes se descartarían.
    return url if url and await is_tenant_operational(tenant_id) else None


async def _abrir_chat(session: Any, estado: EstadoTienda) -> EstadoTienda:
    """Con el asistente publicado, el chat web admite la tienda. Una pausada no lo abre: lo hace `reanudar`."""
    tienda = estado.tienda
    if tienda is None or not estado.subdominio or not con_asistente(estado):
        return estado
    if (tienda.retired_from or tienda.status) != "publicada":
        return estado
    nuevos = await asistente.permitir(session, tienda.tenant_id, estado.subdominio)
    return replace(estado, sitios_del_chat=tuple(nuevos))


async def versiones(
    tenant_id: uuid.UUID, *, limite: int, antes_de: int | None, publicadas: bool = False
) -> list[StorefrontVersion]:
    """Las versiones de la tienda, de la más nueva a la más vieja. `publicadas`: solo las que el público llegó a ver."""
    async with get_session() as session:
        tienda = await _tienda(session, tenant_id)
        if tienda is None:
            return []
        consulta = select(StorefrontVersion).where(
            StorefrontVersion.tenant_id == tenant_id,
            StorefrontVersion.storefront_id == tienda.id,
            StorefrontVersion.deleted_at.is_(None),
            StorefrontVersion.is_proposal.is_(False),
        )
        if publicadas:
            consulta = consulta.where(StorefrontVersion.first_published_at.is_not(None))
        if antes_de is not None:
            consulta = consulta.where(StorefrontVersion.number < antes_de)
        filas = await session.execute(consulta.order_by(StorefrontVersion.number.desc()).limit(limite))
        return list(filas.scalars())


async def version(tenant_id: uuid.UUID, version_id: uuid.UUID) -> StorefrontVersion | None:
    async with get_session() as session:
        tienda = await _tienda(session, tenant_id)
        return await _version(session, tenant_id, tienda.id, version_id) if tienda else None


async def marcar_vista(tenant_id: uuid.UUID, version_id: uuid.UUID) -> None:
    """La tienda sirvió esta versión con su enlace de vista previa. Solo anota la primera vez y si hace falta."""
    ahora = datetime.now(UTC)
    async with get_session() as session:
        await session.execute(
            update(StorefrontVersion)
            .where(
                StorefrontVersion.tenant_id == tenant_id,
                StorefrontVersion.id == version_id,
                StorefrontVersion.needs_preview.is_(True),
                StorefrontVersion.previewed_at.is_(None),
            )
            .values(previewed_at=ahora, updated_at=ahora)
        )


# ------------------------------------------------------------------ escritura
async def nueva_version(
    session: Any,
    tienda: Storefront,
    config: ConfigTienda,
    *,
    base_version_id: uuid.UUID | None,
    autor: uuid.UUID | None,
    **marcas: Any,
) -> StorefrontVersion:
    """Agrega una versión. La tienda debe estar bloqueada: el número sale del último."""
    ultimo = (
        await session.execute(
            select(func.max(StorefrontVersion.number)).where(
                StorefrontVersion.tenant_id == tienda.tenant_id, StorefrontVersion.storefront_id == tienda.id
            )
        )
    ).scalar()
    nueva = StorefrontVersion(
        tenant_id=tienda.tenant_id,
        storefront_id=tienda.id,
        number=(ultimo or 0) + 1,
        schema_version=config.schema_version,
        config=para_guardar(config),
        base_version_id=base_version_id,
        created_by=autor,
        **marcas,
    )
    session.add(nueva)
    await session.flush()
    return nueva


def _por_revisar(vigente: StorefrontVersion | None) -> dict[str, Any]:
    """Lo que falta revisar pasa a la versión editada: cambiar una coma no salta la revisión de lo que escribió la IA."""
    if vigente is None:
        return {}
    campos = ("needs_preview", "needs_acceptance", "previewed_at", "accepted_at", "accepted_by")
    return {c: getattr(vigente, c) for c in campos}


def validar(config: ConfigTienda) -> None:
    """Lo que no cabe en el esquema: hoy, el contraste."""
    if colores := revisar_contraste(config):
        raise ContrasteInsuficiente(colores)


async def guardar_borrador(
    tenant_id: uuid.UUID, config: ConfigTienda, *, lock_version: int, autor: uuid.UUID | None
) -> EstadoTienda:
    """Guarda la configuración como versión nueva y la deja de borrador. Lo publicado no cambia.

    `lock_version` 0 = todavía no hay tienda. Guardar lo mismo que ya está no crea otra versión."""
    validar(config)
    if config.marca.logo and logo.abrir(await tenant_slug(tenant_id) or "", config.marca.logo) is None:
        # Solo al guardar: si el archivo se perdiera después, publicar una versión anterior debe seguir sirviendo.
        raise TiendaError(422, "logo_inexistente", "Ese logo no existe en tu negocio. Súbelo otra vez.")
    try:
        async with get_session() as session:
            tienda = await _tienda(session, tenant_id, bloquear=True)
            if (tienda.lock_version if tienda else 0) != lock_version:
                raise _cambio()
            if tienda is None:
                tienda = Storefront(tenant_id=tenant_id, status="borrador", lock_version=0)
                session.add(tienda)
                await session.flush()
            vigente_id = tienda.draft_version_id or tienda.published_version_id
            vigente = await _version(session, tenant_id, tienda.id, vigente_id)
            if vigente is None or leer(vigente.config, vigente.schema_version) != config:
                nueva = await nueva_version(
                    session, tienda, config, base_version_id=vigente_id, autor=autor, **_por_revisar(vigente)
                )
                tienda.draft_version_id = nueva.id
                tienda.lock_version += 1
                await session.flush()
            return await _estado(session, tenant_id, tienda)
    except IntegrityError as exc:
        # Dos altas a la vez: el índice único deja una sola tienda viva.
        if "uq_pack_commerce_storefronts_tenant_viva" in str(exc.orig):
            raise _cambio() from exc
        raise


async def _exigir_derecho(tenant_id: uuid.UUID) -> None:
    """Levanta si el plan no incluye la tienda o si la suscripción no está al día."""
    from core.billing.enforcement import is_tenant_operational

    await exigir_tienda(tenant_id)
    if not await is_tenant_operational(tenant_id):
        raise TiendaError(
            409, "suscripcion_no_vigente", "Tu suscripción no está al día. Renuévala para publicar la tienda."
        )


async def _tienda_para_escribir(session: Any, tenant_id: uuid.UUID, lock_version: int) -> Storefront:
    tienda = await _tienda(session, tenant_id, bloquear=True)
    if tienda is None:
        raise TiendaError(404, "not_found", "Todavía no hay una tienda.")
    if tienda.lock_version != lock_version:
        raise _cambio()
    return tienda


async def _tomar(session: Any, tienda: Storefront, nombre: str) -> None:
    """Deja `nombre` como dirección de la tienda, o levanta el motivo con otras opciones libres."""
    if await direccion.propio(session, tienda.tenant_id, tienda.id, nombre) is None:
        # El tope va primero: si no, una tienda que ya no puede cambiar sabría qué nombres están libres.
        if await direccion.usadas(session, tienda.tenant_id, tienda.id) >= direccion.MAX_DIRECCIONES:
            mensaje = f"Ya usaste {direccion.MAX_DIRECCIONES} direcciones. Puedes volver a una de las anteriores."
            raise TiendaError(409, "direcciones_al_tope", mensaje)
        otras = {"alternativas": await direccion.alternativas(session, tienda.tenant_id, nombre)}
        if not direccion.bien_formado(nombre):
            mensaje = "Usa solo letras sin tilde, números y guiones, hasta 63, sin guion al comienzo ni al final."
            raise TiendaError(422, "subdominio_invalido", mensaje, otras)
        if nombre not in await direccion.libres(session, tienda.tenant_id, [nombre]):
            raise _no_disponible(otras)
    if not await direccion.poner(session, tienda, nombre):
        raise _no_disponible({"alternativas": await direccion.alternativas(session, tienda.tenant_id, nombre)})


def _no_disponible(detalles: dict[str, Any]) -> TiendaError:
    return TiendaError(409, "subdominio_no_disponible", "Esa dirección no está disponible. Elige otra.", detalles)


async def disponibilidad(tenant_id: uuid.UUID, texto: str) -> tuple[str, bool, list[str]]:
    """El nombre que saldría de `texto`, si se puede tomar y otras opciones. Una dirección propia sí se puede."""
    nombre = direccion.normalizar(texto)
    async with get_session() as session:
        tienda = await _tienda(session, tenant_id)
        libre = bool(nombre) and (
            nombre in await direccion.libres(session, tenant_id, [nombre])
            or (tienda is not None and await direccion.propio(session, tenant_id, tienda.id, nombre) is not None)
        )
        return nombre, libre, [] if libre else await direccion.alternativas(session, tenant_id, nombre)


async def cambiar_subdominio(tenant_id: uuid.UUID, nombre: str, *, lock_version: int) -> EstadoTienda:
    """Cambia la dirección de una tienda que ya se publicó. La anterior sigue siendo suya y lleva a la nueva."""
    await _exigir_derecho(tenant_id)
    async with get_session() as session:
        tienda = await _tienda_para_escribir(session, tenant_id, lock_version)
        if tienda.status == "borrador":
            raise TiendaError(409, "estado_invalido", "La dirección se elige al publicar la tienda.")
        actual = await direccion.vigente(session, tenant_id, tienda.id)
        if actual is None or actual.name != nombre:
            await _tomar(session, tienda, nombre)
            tienda.lock_version += 1
            await session.flush()
        return await _abrir_chat(session, await _estado(session, tenant_id, tienda))


async def publicar(
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    *,
    lock_version: int,
    autor: uuid.UUID | None,
    subdominio: str | None = None,
    confirmo_revision: bool = False,
) -> EstadoTienda:
    """Publica una versión: el borrador que se acaba de ver o una anterior (volver atrás).

    Con contenido de la IA exige que se haya abierto en la vista previa y, una vez, `confirmo_revision` (HU-TDA-14).

    Si la tienda no tiene dirección, aquí la toma: `subdominio` o, sin él, la que sale del nombre de la marca. Si no se
    puede, no se publica nada. Una tienda pausada recibe la versión nueva pero sigue pausada: solo `reanudar` la abre."""
    await _exigir_derecho(tenant_id)
    async with get_session() as session:
        tienda = await _tienda_para_escribir(session, tenant_id, lock_version)
        elegida = await _version(session, tenant_id, tienda.id, version_id)
        if elegida is None:
            raise TiendaError(404, "not_found", "Esa versión no existe.")
        if elegida.is_proposal:
            raise TiendaError(409, "propuesta_sin_elegir", "Primero elige esa propuesta.")
        if elegida.falta_ver:
            raise TiendaError(409, "falta_vista_previa", "Antes de publicar, mira cómo quedó en la vista previa.")
        if elegida.falta_aceptar:
            if not confirmo_revision:
                raise TiendaError(
                    409, "falta_confirmar", "Confirma que revisaste la tienda y que puedes usar esta marca."
                )
            elegida.accepted_at = datetime.now(UTC)
            elegida.accepted_by = autor
        actual = await direccion.vigente(session, tenant_id, tienda.id)
        if actual is None:
            marca = leer(elegida.config, elegida.schema_version).marca.nombre
            await _tomar(session, tienda, subdominio or direccion.normalizar(marca))
        elif subdominio not in (None, actual.name):
            raise TiendaError(409, "ya_tiene_direccion", "Tu tienda ya tiene dirección. Cámbiala aparte.")
        ahora = datetime.now(UTC)
        if elegida.first_published_at is None:
            elegida.first_published_at = ahora
        tienda.published_version_id = elegida.id
        if tienda.draft_version_id == elegida.id:
            tienda.draft_version_id = None
        tienda.published_at = ahora
        tienda.published_by = autor
        if tienda.status == "borrador":
            tienda.status = "publicada"
        _recuperar(tienda)
        tienda.lock_version += 1
        await session.flush()
        return await _abrir_chat(session, await _estado(session, tenant_id, tienda))


async def pausar(tenant_id: uuid.UUID, *, lock_version: int) -> EstadoTienda:
    """Cierra la tienda al público. No exige plan ni bandera: cerrar siempre se puede."""
    async with get_session() as session:
        tienda = await _tienda_para_escribir(session, tenant_id, lock_version)
        if tienda.status != "publicada":
            raise TiendaError(409, "estado_invalido", "Solo se pausa una tienda publicada.")
        tienda.status = "pausada"
        tienda.lock_version += 1
        await session.flush()
        return await _estado(session, tenant_id, tienda)


async def reanudar(tenant_id: uuid.UUID, *, lock_version: int) -> EstadoTienda:
    await _exigir_derecho(tenant_id)
    async with get_session() as session:
        tienda = await _tienda_para_escribir(session, tenant_id, lock_version)
        if tienda.status != "pausada":
            raise TiendaError(409, "estado_invalido", "Solo se reanuda una tienda pausada.")
        tienda.status = "publicada"
        tienda.ineligible_since = None
        tienda.lock_version += 1
        await session.flush()
        return await _abrir_chat(session, await _estado(session, tenant_id, tienda))


# ------------------------------------------------------------------ retiro y regreso (cron)
def _recuperar(tienda: Storefront) -> None:
    """El negocio tiene derecho a la tienda: borra el conteo y, si estaba retirada, la devuelve como estaba."""
    tienda.ineligible_since = None
    if tienda.status == "retirada":
        tienda.status = tienda.retired_from or "publicada"
        tienda.retired_from = None


async def revisar_derecho(tenant_id: uuid.UUID, *, ahora: datetime) -> str | None:
    """Revisa la tienda de un negocio (dentro de su `tenant_scope`). Devuelve `retirada`, `recuperada` o `None`."""
    from core.billing.enforcement import is_tenant_operational

    async with get_session() as session:
        tienda = await _tienda(session, tenant_id, bloquear=True)
        if tienda is None or tienda.status == "borrador":
            return None
        # Se lee con la tienda ya bloqueada: un pago que entra mientras tanto no la retira.
        if await tienda_del_negocio(tenant_id) and await is_tenant_operational(tenant_id):
            volvio = tienda.status == "retirada"
            _recuperar(tienda)
            if volvio:
                tienda.lock_version += 1
            return "recuperada" if volvio else None
        if tienda.status == "retirada":
            return None
        if tienda.ineligible_since is None:
            tienda.ineligible_since = ahora
            return None
        if ahora - tienda.ineligible_since < GRACIA:
            return None
        tienda.retired_from = tienda.status
        tienda.status = "retirada"
        tienda.lock_version += 1
        return "retirada"
