"""Acciones de gestión de cuentas y RBAC (fuente única del panel SSR y la API).

Cada función devuelve un **mensaje de error** (`str`) o `None` si quedó aplicado;
así el SSR lo muestra como flash y la API lo traduce a un error HTTP, sin duplicar
la lógica de permisos (ADR-0076/0077).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, select, update

from core.access.roles import packs_sin_herencia
from core.admin.auth import hash_password, revocar_sesiones
from core.admin.permissions import (
    ACCESS_NONE,
    OPT_IN_SECTIONS,
    OWNER_GRANTABLE_SECTIONS,
    OWNER_ONLY_SECTIONS,
    VALID_ACCESS,
    _tenant_user_role,
    acceso_por_rol,
    catalog,
    es_de_pack,
    pack_section_keys,
    seccion_padre,
)
from core.db.models import (
    AccountDevice,
    Admin,
    AdminPermission,
    PasswordResetToken,
    PushToken,
    Tenant,
    TenantInvitation,
    TenantUser,
)
from core.db.session import get_session
from core.mcp.types import PackProfile
from core.plugin_manager import plugin_manager
from core.security.roles import ROLES_DE_PLATAFORMA, es_tester
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id, tenant_scope

log = get_logger(__name__)

VALID_ROLES = ("master", "owner", "colaborador")

CUENTA_ELIMINADA = "esa cuenta fue eliminada: reactívala desde Equipo"


def _ahora() -> datetime:
    return datetime.now(UTC)


@dataclass(slots=True)
class AltaResultado:
    """Resultado de un alta: cuenta creada o invitación enviada (ADR-0081)."""

    estado: str  # "creado" | "invitado"


# ------------------------------------------------------------------ helpers
def scope_del_negocio(tenant_id: uuid.UUID | None) -> Any:
    """`tenant_scope` del negocio (para que la suscripción se lea con su RLS al medir el tope)
    o un contexto vacío si el alta no es para un negocio (una cuenta global del master)."""
    from contextlib import nullcontext

    from core.shared.tenant import tenant_scope

    return tenant_scope(tenant_id) if tenant_id is not None else nullcontext()


async def resolve_tenant_id(slug: str) -> uuid.UUID | None:
    async with get_session() as session:
        return (
            await session.execute(select(Tenant.id).where(Tenant.slug == slug))
        ).scalar_one_or_none()


async def ensure_tenant_link(admin_id: uuid.UUID, tenant_id: uuid.UUID, role: str) -> None:
    """Vincula un admin a un tenant si no lo estaba (idempotente)."""
    async with get_session() as session:
        existing = (
            await session.execute(
                select(TenantUser).where(
                    TenantUser.admin_id == admin_id, TenantUser.tenant_id == tenant_id
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            session.add(TenantUser(tenant_id=tenant_id, admin_id=admin_id, role=role))


async def es_miembro_del_negocio(admin_id: uuid.UUID, tid: uuid.UUID | None) -> bool:
    """La cuenta está vinculada al negocio `tid` (cualquier rol). Es la comprobación mínima para
    LEER su estado desde ese negocio; las escrituras exigen además `target_allowed_for_owner`."""
    if tid is None:
        return False
    async with get_session() as session:
        vinculo = (
            await session.execute(
                select(TenantUser.admin_id).where(
                    TenantUser.admin_id == admin_id, TenantUser.tenant_id == tid
                )
            )
        ).scalar_one_or_none()
    return vinculo is not None


async def target_allowed_for_owner(
    admin_id: uuid.UUID, tid: uuid.UUID | None, *, actor: Admin | None = None
) -> bool:
    """Un owner solo gestiona cuentas EXCLUSIVAS de su tenant (no masters ni testers,
    ni cuentas con permisos globales o vinculadas a otros tenants) y, desde ADR-0136,
    solo las de rol `colaborador`: los propietarios son pares entre sí (un propietario
    invitado no toca al propietario real, ni al revés); a un owner lo gestiona el master.
    La regla es la misma para el tester (ADR-0134), que actúa como dueño del negocio
    activo: gestiona colaboradores, no propietarios. `actor` queda por compatibilidad."""
    if tid is None:
        return False
    async with get_session() as session:
        target = await session.get(Admin, admin_id)
        # Un tester (ADR-0134) es una cuenta de plataforma, como un master.
        if target is None or target.role in ROLES_DE_PLATAFORMA:
            return False
        link = (
            await session.execute(
                select(TenantUser.role).where(
                    TenantUser.admin_id == admin_id, TenantUser.tenant_id == tid
                )
            )
        ).scalar_one_or_none()
        if link is None:
            return False
        if link != "colaborador":
            return False
        global_perms = (
            await session.execute(
                select(func.count())
                .select_from(AdminPermission)
                .where(
                    AdminPermission.admin_id == admin_id,
                    AdminPermission.tenant_id.is_(None),
                )
            )
        ).scalar_one()
        other_links = (
            await session.execute(
                select(func.count())
                .select_from(TenantUser)
                .where(TenantUser.admin_id == admin_id, TenantUser.tenant_id != tid)
            )
        ).scalar_one()
    return global_perms == 0 and other_links == 0


async def _error_si_eliminada(admin_id: uuid.UUID) -> str | None:
    """Bloquea cualquier gestión sobre una cuenta dada de baja (ADR-0198)."""
    async with get_session() as session:
        target = await session.get(Admin, admin_id)
    if target is None:
        return "admin no encontrado"
    return CUENTA_ELIMINADA if target.deleted_at is not None else None


async def apply_pack_roles(
    values: list[str], tenant_id: uuid.UUID | None, admin_id: uuid.UUID | None
) -> list[str]:
    """Avisa a los packs los roles de colaborador otorgados (ADR-0066). Devuelve los que fallaron.

    Un fallo del pack no lanza, para que quien llama decida: el alta se deshace y una invitación ya aceptada queda
    sin acceso a ese pack (`negar_packs_sin_perfil`). Ignorarlo deja una cuenta que nadie sabe que está incompleta.
    """
    if not values or tenant_id is None or admin_id is None:
        return []
    fallidos: list[str] = []
    modules = {m.id: m for m in plugin_manager.list_modules()}
    for value in values:
        pack_id, _, role_id = value.partition(":")
        module = modules.get(pack_id)
        if module is None or not role_id:
            continue
        try:
            await module.on_collaborator_role(tenant_id, admin_id, role_id)
        except Exception:
            log.error("on_collaborator_role_failed", pack=pack_id, role=role_id, tenant_id=str(tenant_id), exc_info=True)
            fallidos.append(value)
    return fallidos


async def negar_packs_sin_perfil(fallidos: list[str], tenant_id: uuid.UUID, admin_id: uuid.UUID) -> None:
    """La cuenta ya entró al negocio pero el pack no creó su perfil: se le niega ese pack y queda en la auditoría.

    Sin perfil heredaría la lectura de un colaborador de oficina, que no es lo que le dieron."""
    from core.shared.audit import record_audit

    packs = sorted({v.partition(":")[0] for v in fallidos})
    if not packs:
        return
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            con_fila = set(
                (
                    await session.execute(
                        select(AdminPermission.section).where(
                            AdminPermission.admin_id == admin_id,
                            AdminPermission.tenant_id == tenant_id,
                            AdminPermission.section.in_(packs),
                        )
                    )
                ).scalars()
            )
            session.add_all(
                AdminPermission(admin_id=admin_id, section=p, access=ACCESS_NONE, tenant_id=tenant_id)
                for p in packs
                if p not in con_fila
            )
        await record_audit(
            "sistema", "perfil_de_pack_fallido", input_data={"admin_id": str(admin_id), "roles": fallidos}
        )


async def _deshacer_alta(admin_id: uuid.UUID, tenant_id: uuid.UUID | None, pack_roles: list[str]) -> None:
    """Borra la cuenta que se acaba de crear en esta misma petición: nadie la ha usado y su correo queda libre.

    El pack pudo fallar después de guardar el perfil: primero se le pide darlo de baja."""
    modules = {m.id: m for m in plugin_manager.list_modules()}
    for value in pack_roles:
        pack_id, _, role_id = value.partition(":")
        module = modules.get(pack_id)
        if module is None or not role_id:
            continue
        try:
            await module.on_collaborator_role_removed(tenant_id, admin_id, role_id)
        except Exception:
            log.error("on_collaborator_role_removed_failed", pack=pack_id, role=role_id, exc_info=True)
    async with scope_del_negocio(tenant_id), get_session() as session:
        await session.execute(delete(TenantUser).where(TenantUser.admin_id == admin_id))
        await session.execute(delete(Admin).where(Admin.id == admin_id))


# ------------------------------------------------------------------ acciones
async def create_collaborator(
    *,
    actor: Admin,
    email: str,
    password: str,
    role: str,
    username: str = "",
    nombre: str = "",
    telefono: str = "",
    tenant_slug: str = "",
    pack_roles: list[str] | None = None,
) -> AltaResultado | str:
    is_master = actor.role == "master"
    email = email.strip().lower()
    if not email or not password:
        return "email y contraseña son obligatorios"
    if role not in VALID_ROLES:
        return "rol inválido"
    if role == "master" and not is_master:
        return "no puedes crear un master de plataforma"
    if role == "owner" and not is_master and not es_tester(actor):
        # ADR-0048 §3 y ADR-0136: un propietario crea colaboradores; otro propietario lo
        # vincula el master.
        return "un propietario solo crea colaboradores; a otro propietario lo vincula el master"

    if is_master:
        admin_role = "master" if role == "master" else "colaborador"
        # Sin slug, la cuenta cae en el negocio activo (D-SPEC-34: el negocio ya no se elige).
        tenant_id = await resolve_tenant_id(tenant_slug) if tenant_slug else get_current_tenant_id()
        tenant_role = "colaborador" if role == "colaborador" else "owner"
    else:
        admin_role = "colaborador"
        tenant_id = get_current_tenant_id()
        if tenant_id is None:
            return "no hay tenant activo"
        tenant_role = "owner" if role == "owner" else "colaborador"

    # Solo roles de los packs activos en el negocio (#870), antes de escribir nada.
    error = await validar_pack_roles(pack_roles or [], tenant_id)
    if error is not None:
        return error

    async with get_session() as session:
        existing = (
            await session.execute(select(Admin).where(Admin.email == email))
        ).scalar_one_or_none()
        existing_id = existing.id if existing is not None else None
        existing_eliminada = existing is not None and existing.deleted_at is not None

    if existing_eliminada:
        # Baja lógica (ADR-0198): el correo sigue siendo la identidad y el ancla del historial.
        # No se reasigna solo: reactivar la misma cuenta es una acción explícita del master
        # (o del dueño que la dio de baja), para que nadie herede historial ajeno.
        return CUENTA_ELIMINADA

    if existing_id is not None:
        # Identidad ya registrada: no se duplica ni se toca su contraseña; se
        # invita al negocio y el usuario debe aceptar (ADR-0081).
        if tenant_id is None:
            return f"el admin {email} ya existe"
        from core.admin.invitations_service import crear_invitacion

        error = await crear_invitacion(
            tenant_id=tenant_id,
            admin_id=existing_id,
            invited_by=actor.id,
            role=tenant_role,
            pack_roles=pack_roles or [],
        )
        if error is not None:
            return error
        return AltaResultado(estado="invitado")

    async with scope_del_negocio(tenant_id), get_session() as session:
        if tenant_id is not None and tenant_role == "colaborador":
            # Tope de colaboradores del plan (D-35, ADR-0142): `QuotaExceeded` antes de crear
            # la cuenta; el caller lo traduce (409 `plan_limit_colaboradores`).
            from core.billing.enforcement import enforce_growth

            await enforce_growth(tenant_id, "colaboradores", session=session)
        usuario = username.strip() or None
        if usuario:
            ocupado = (
                await session.execute(select(Admin.id).where(Admin.username == usuario))
            ).scalar_one_or_none()
            if ocupado is not None:
                return "ese nombre de usuario ya está en uso"
        new_admin = Admin(
            email=email,
            username=usuario,
            nombre=nombre.strip() or None,
            telefono=telefono.strip() or None,
            password_hash=hash_password(password),
            role=admin_role,
        )
        session.add(new_admin)
        await session.flush()
        new_admin_id = new_admin.id
        if tenant_id is not None:
            session.add(TenantUser(tenant_id=tenant_id, admin_id=new_admin.id, role=tenant_role))

    if await apply_pack_roles(pack_roles or [], tenant_id, new_admin_id):
        await _deshacer_alta(new_admin_id, tenant_id, pack_roles or [])
        return "no se pudo crear el perfil de esa cuenta: no se creó nada, inténtalo de nuevo"
    return AltaResultado(estado="creado")


async def reset_password(*, actor: Admin, admin_id: uuid.UUID, password: str) -> str | None:
    if not password:
        return "la contraseña no puede estar vacía"
    if actor.role != "master" and not await target_allowed_for_owner(
        admin_id, get_current_tenant_id(), actor=actor
    ):
        return "no puedes cambiar esa contraseña"
    async with get_session() as session:
        admin = await session.get(Admin, admin_id)
        if admin is None:
            return "admin no encontrado"
        if admin.deleted_at is not None:
            return CUENTA_ELIMINADA
        admin.password_hash = hash_password(password)
        # Cambiar la contraseña desde Colaboradores cierra las sesiones abiertas de esa
        # cuenta (panel y app): quien tenía el token viejo vuelve al login.
        await revocar_sesiones(session, admin_id)
    return None


def _valid_sections() -> dict[str, str]:
    # Incluye las sub-secciones que aportan los packs (ADR-0063), p. ej.
    # `pack_calendar:notificaciones`, no solo el id del plugin.
    sections = set(plugin_manager.active_ids()) | pack_section_keys(plugin_manager.list_modules())
    return catalog(sections)


def secciones_del_catalogo() -> list[str]:
    """Claves de sección otorgables (core + packs) para la grilla de permisos."""
    return list(_valid_sections())


async def grant_permission(
    *,
    actor: Admin,
    admin_id: uuid.UUID,
    section: str,
    access: str,
    tenant_slug: str = "",
) -> str | None:
    is_master = actor.role == "master"
    if section not in _valid_sections():
        return "sección inválida"
    if access not in VALID_ACCESS:
        return "acceso inválido"
    if (error := await _error_si_eliminada(admin_id)) is not None:
        return error

    if is_master:
        tenant_id = await resolve_tenant_id(tenant_slug) if tenant_slug else None
        if tenant_slug and tenant_id is None:
            return "tenant no encontrado"
    else:
        if section in OWNER_GRANTABLE_SECTIONS:
            return "no puedes otorgar esa sección"
        if not await target_allowed_for_owner(admin_id, get_current_tenant_id(), actor=actor):
            return "no puedes otorgar permisos a esa cuenta"
        tenant_id = get_current_tenant_id()
    if access == ACCESS_NONE and (tenant_id is None or section in OWNER_ONLY_SECTIONS):
        # Una denegación es por negocio (ADR-0136); Colaboradores no se deniega por fila.
        return "una denegación es por negocio"

    async with get_session() as session:
        if access == ACCESS_NONE and seccion_padre(section) is None:
            # Denegar un pack completo borra las filas de sus sub-secciones en ese negocio,
            # igual que `revoke_permission`: si no, un grant viejo de sub-sección seguiría
            # mandando sobre la denegación del pack (ADR-0136).
            await session.execute(
                delete(AdminPermission).where(
                    AdminPermission.admin_id == admin_id,
                    AdminPermission.section.like(f"{section}:%"),
                    AdminPermission.tenant_id == tenant_id,
                )
            )
        row = (
            await session.execute(
                select(AdminPermission).where(
                    AdminPermission.admin_id == admin_id,
                    AdminPermission.section == section,
                    AdminPermission.tenant_id.is_(None)
                    if tenant_id is None
                    else AdminPermission.tenant_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            session.add(
                AdminPermission(
                    admin_id=admin_id, section=section, access=access, tenant_id=tenant_id
                )
            )
        else:
            row.access = access
    return None


async def _sin_herencia_para_guardar(
    admin_id: uuid.UUID, tenant_id: uuid.UUID | None, secciones: Iterable[str]
) -> frozenset[str]:
    """Packs que la cuenta no hereda, antes de abrir la escritura (ADR-0241). Si un pack no responde, el error sube y no
    se guarda nada: con una respuesta supuesta quedarían permisos que el dueño no pidió."""
    role = await _tenant_user_role(admin_id, tenant_id)
    return await packs_sin_herencia(tenant_id, admin_id, role, secciones, estricto=True)


async def _hay_acceso_que_tapar(
    session: Any,
    admin_id: uuid.UUID,
    section: str,
    role: str | None,
    tenant_id: uuid.UUID | None,
    sin_herencia: frozenset[str] = frozenset(),
) -> bool:
    """¿Denegar en este alcance necesita una fila `none`? Sí si el rol hereda la sección (la misma
    regla que la resolución, ADR-0169 §1) o, en una sección que no hereda (opt-in o de un pack en
    `sin_herencia`, ADR-0241), si una fila global (de un master), suya o del pack completo,
    le da acceso en todos los negocios: el `none` del negocio la tapa (`resolver_explicito`)."""
    if section in OWNER_ONLY_SECTIONS:
        return False
    if acceso_por_rol(section, role, tenant_id, sin_herencia) is not None:
        return True
    if tenant_id is None or not (section in OPT_IN_SECTIONS or es_de_pack(section, sin_herencia)):
        return False
    global_ = (
        await session.execute(
            select(AdminPermission.id).where(
                AdminPermission.admin_id == admin_id,
                AdminPermission.section.in_([section, seccion_padre(section) or section]),
                AdminPermission.tenant_id.is_(None),
                AdminPermission.access != ACCESS_NONE,
            )
        )
    ).first()
    return global_ is not None


async def revoke_permission(
    *,
    actor: Admin,
    admin_id: uuid.UUID,
    section: str,
    tenant_slug: str = "",
) -> str | None:
    """Quita el acceso a la sección (ADR-0136).

    Con alcance de negocio y un miembro cuyo rol heredaría la sección (`owner` → write,
    `colaborador` → read), «revocar» guarda una denegación (`none`): así la sección
    desaparece de verdad del menú, de Ctrl+K y de la API. Si no hay default que tapar
    (alcance global, sección de plataforma, cuenta sin vínculo), borra la fila como antes.
    Si la sección es un pack completo (`pack_cobranza`), borra también las filas de sus
    sub-secciones en ese alcance, para que la denegación del pack prevalezca.
    """
    is_master = actor.role == "master"
    if section not in _valid_sections():
        return "sección inválida"
    if is_master:
        tenant_id = await resolve_tenant_id(tenant_slug) if tenant_slug else None
        if tenant_slug and tenant_id is None:
            return "tenant no encontrado"
    else:
        if not await target_allowed_for_owner(admin_id, get_current_tenant_id(), actor=actor):
            return "no puedes revocar permisos de esa cuenta"
        tenant_id = get_current_tenant_id()
    alcance = (
        AdminPermission.tenant_id.is_(None)
        if tenant_id is None
        else AdminPermission.tenant_id == tenant_id
    )
    sin_herencia = await _sin_herencia_para_guardar(admin_id, tenant_id, [section])
    async with get_session() as session:
        if seccion_padre(section) is None:
            await session.execute(
                delete(AdminPermission).where(
                    AdminPermission.admin_id == admin_id,
                    AdminPermission.section.like(f"{section}:%"),
                    alcance,
                )
            )
        role = None
        if tenant_id is not None:
            role = (
                await session.execute(
                    select(TenantUser.role).where(
                        TenantUser.admin_id == admin_id, TenantUser.tenant_id == tenant_id
                    )
                )
            ).scalar_one_or_none()
        hereda = await _hay_acceso_que_tapar(session, admin_id, section, role, tenant_id, sin_herencia)
        if not hereda and (padre := seccion_padre(section)) is not None:
            # El pack completo otorgado en este alcance también abre la sub-sección: hay que taparlo.
            hereda = (
                await session.execute(
                    select(AdminPermission.id).where(
                        AdminPermission.admin_id == admin_id,
                        AdminPermission.section == padre,
                        alcance,
                        AdminPermission.access != ACCESS_NONE,
                    )
                )
            ).first() is not None
        row = (
            await session.execute(
                select(AdminPermission).where(
                    AdminPermission.admin_id == admin_id,
                    AdminPermission.section == section,
                    alcance,
                )
            )
        ).scalar_one_or_none()
        if not hereda:
            if row is not None:
                await session.delete(row)
        elif row is None:
            session.add(
                AdminPermission(
                    admin_id=admin_id, section=section, access=ACCESS_NONE, tenant_id=tenant_id
                )
            )
        else:
            row.access = ACCESS_NONE
    return None


def filas_a_escribir(
    permissions: dict[str, str],
    role: str | None,
    tenant_id: uuid.UUID | None,
    tapan: set[str],
    sin_herencia: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Filas explícitas que hacen falta para que la grilla quede como se pidió (función pura).

    - Un valor igual al que el rol ya hereda no se guarda: así «Guardar» no convierte lo heredado
      en explícito.
    - Un pack en `none` deniega todas sus sub-secciones (la resolución cae a la fila del pack cuando
      la sub-sección no tiene fila): la grilla manda las sub-secciones con su valor heredado, y ese
      valor no se escribe. Solo una sub-sección con un valor distinto al heredado queda como
      excepción explícita.
    - `none` solo se guarda si hay algo que tapar: lo que da el rol (`tapan`, ADR-0136) o la fila del pack que se
      está guardando. Si el pack ya deniega, no hace falta.
    """
    filas: dict[str, str] = {}
    for section, access in sorted(permissions.items(), key=lambda kv: seccion_padre(kv[0]) is not None):
        padre = seccion_padre(section)
        fila_padre = filas.get(padre) if padre else None
        if access == ACCESS_NONE:
            if fila_padre == ACCESS_NONE or (section not in tapan and fila_padre is None):
                continue
        elif section not in OWNER_ONLY_SECTIONS:
            por_rol = acceso_por_rol(section, role, tenant_id, sin_herencia)
            base = fila_padre if fila_padre not in (None, ACCESS_NONE) else por_rol
            if access == base:
                continue
        filas[section] = access
    return filas


async def set_permissions(
    *,
    actor: Admin,
    admin_id: uuid.UUID,
    permissions: dict[str, str],
    tenant_slug: str = "",
) -> str | None:
    """Aplica en bloque los permisos de un colaborador (grilla, D-SPEC-34-1).

    Reemplaza las filas explícitas de `admin_permissions` del colaborador en el alcance
    (negocio o global): se borran todas y se reescriben desde `permissions`
    (`sección → none|read|write`). Una sección ausente del mapa vuelve al default del rol.
    `none` se guarda como fila solo cuando el rol heredaría la sección (ADR-0136); si no,
    la ausencia de fila ya la deniega. Reusa la validación de alcance de grant/revoke.
    """
    is_master = actor.role == "master"
    catalogo = _valid_sections()
    for section, access in permissions.items():
        if section not in catalogo:
            return f"sección inválida: {section}"
        if access not in VALID_ACCESS:
            return f"acceso inválido: {access}"
    if (error := await _error_si_eliminada(admin_id)) is not None:
        return error

    if is_master:
        tenant_id = await resolve_tenant_id(tenant_slug) if tenant_slug else None
        if tenant_slug and tenant_id is None:
            return "tenant no encontrado"
    else:
        if not await target_allowed_for_owner(admin_id, get_current_tenant_id(), actor=actor):
            return "no puedes cambiar los permisos de esa cuenta"
        for section in permissions:
            if section in OWNER_GRANTABLE_SECTIONS:
                return f"no puedes otorgar {section}"
        tenant_id = get_current_tenant_id()

    alcance = (
        AdminPermission.tenant_id.is_(None)
        if tenant_id is None
        else AdminPermission.tenant_id == tenant_id
    )
    sin_herencia = await _sin_herencia_para_guardar(admin_id, tenant_id, permissions)
    async with get_session() as session:
        role = None
        if tenant_id is not None:
            role = (
                await session.execute(
                    select(TenantUser.role).where(
                        TenantUser.admin_id == admin_id, TenantUser.tenant_id == tenant_id
                    )
                )
            ).scalar_one_or_none()

        await session.execute(
            delete(AdminPermission).where(AdminPermission.admin_id == admin_id, alcance)
        )

        tapan = {
            section
            for section, access in permissions.items()
            if access == ACCESS_NONE
            and await _hay_acceso_que_tapar(session, admin_id, section, role, tenant_id, sin_herencia)
        }
        for section, access in filas_a_escribir(permissions, role, tenant_id, tapan, sin_herencia).items():
            session.add(
                AdminPermission(
                    admin_id=admin_id, section=section, access=access, tenant_id=tenant_id
                )
            )
    return None


async def link_tenant(
    *, actor: Admin, admin_id: uuid.UUID, tenant_slug: str, role: str = "colaborador"
) -> str | None:
    """Vincular un admin existente a un tenant: solo master."""
    if actor.role != "master":
        return "solo un master puede vincular admins"
    if role not in ("owner", "colaborador"):
        return "rol inválido"
    tenant_id = await resolve_tenant_id(tenant_slug)
    if tenant_id is None:
        return "tenant no encontrado"
    if (error := await _error_si_eliminada(admin_id)) is not None:
        return error
    async with get_session() as session:
        row = (
            await session.execute(
                select(TenantUser).where(
                    TenantUser.admin_id == admin_id, TenantUser.tenant_id == tenant_id
                )
            )
        ).scalar_one_or_none()
        if row is None:
            session.add(TenantUser(tenant_id=tenant_id, admin_id=admin_id, role=role))
        else:
            row.role = role
    return None


async def unlink_tenant(*, actor: Admin, admin_id: uuid.UUID, tenant_slug: str) -> str | None:
    """Desvincula una cuenta de un negocio (ADR-0136): borra su `tenant_user` y sus permisos
    de ese negocio, y revoca sus invitaciones pendientes a ese negocio (si no, aceptarlas
    deshacería el unlink). Master: cualquier vínculo. Owner o tester: solo del negocio activo
    y solo a un `colaborador` que no sea cuenta de plataforma, ni tenga permisos globales
    (esos los da y los quita el master), ni sea uno mismo (no exige exclusividad: sacar de
    MI negocio a una cuenta compartida no toca a los demás). Nadie deja un negocio sin
    propietario (las filas de owner se bloquean para que dos desvinculaciones simultáneas
    no lo vacíen). El perfil de gestor de pack-cobranza, si existía, queda sin vínculo y
    la app de campo deja de aceptarlo en el siguiente pedido."""
    is_master = actor.role == "master"
    if actor.id == admin_id:
        return "no puedes desvincularte a ti mismo"
    tenant_id = await resolve_tenant_id(tenant_slug) if tenant_slug else None
    if tenant_id is None:
        return "tenant no encontrado"
    if not is_master and tenant_id != get_current_tenant_id():
        return "solo puedes desvincular cuentas de tu negocio activo"
    async with get_session() as session:
        target = await session.get(Admin, admin_id)
        if target is None:
            return "admin no encontrado"
        link = (
            await session.execute(
                select(TenantUser).where(
                    TenantUser.admin_id == admin_id, TenantUser.tenant_id == tenant_id
                )
            )
        ).scalar_one_or_none()
        if link is None:
            return "la cuenta no está vinculada a ese negocio"
        if not is_master:
            if target.role in ROLES_DE_PLATAFORMA or link.role != "colaborador":
                return "no puedes desvincular esa cuenta"
            permisos_globales = (
                await session.execute(
                    select(func.count())
                    .select_from(AdminPermission)
                    .where(
                        AdminPermission.admin_id == admin_id,
                        AdminPermission.tenant_id.is_(None),
                    )
                )
            ).scalar_one()
            if permisos_globales:
                return "esa cuenta tiene permisos globales: la gestiona el master"
        if link.role == "owner":
            owners = (
                await session.execute(
                    select(TenantUser.admin_id)
                    .where(TenantUser.tenant_id == tenant_id, TenantUser.role == "owner")
                    .with_for_update()
                )
            ).scalars().all()
            if not [o for o in owners if o != admin_id]:
                return "el negocio quedaría sin propietario: vincula otro antes"
        await session.delete(link)
        await session.execute(
            update(TenantInvitation)
            .where(
                TenantInvitation.admin_id == admin_id,
                TenantInvitation.tenant_id == tenant_id,
                TenantInvitation.estado == "pendiente",
            )
            .values(estado="revocada", token_nonce=None, responded_at=func.now())
        )
        await session.execute(
            delete(AdminPermission).where(
                AdminPermission.admin_id == admin_id, AdminPermission.tenant_id == tenant_id
            )
        )
    return None


async def delete_collaborator(
    *,
    actor: Admin,
    admin_id: uuid.UUID,
    current_tenant_id: uuid.UUID | None = None,
    reason: str = "",
) -> str | None:
    """Baja lógica de una cuenta de equipo (ADR-0198).

    Borra el acceso, no la identidad: la fila `admins` conserva correo, usuario y nombre porque
    el historial de cartera guarda el correo como texto (`registrado_por`) y la auditoría
    necesita la identidad real. Se borran vínculos y permisos, se revocan sesiones e
    invitaciones, y por negocio se dan de baja equipos y tokens de push. Los packs reciben
    `on_collaborator_removed` para dar de baja su perfil (p. ej. el Gestor de Cobranza) sin
    borrar sus registros ni sus carteras.
    """
    is_master = actor.role == "master"
    if actor.id == admin_id:
        return "no puedes eliminar tu propia cuenta"
    if not is_master and not await target_allowed_for_owner(
        admin_id, current_tenant_id, actor=actor
    ):
        return "no puedes eliminar esa cuenta"

    async with get_session() as session:
        target = await session.get(Admin, admin_id, with_for_update=True)
        if target is None:
            return "admin no encontrado"
        if target.deleted_at is not None:
            return CUENTA_ELIMINADA
        if target.role in ROLES_DE_PLATAFORMA:
            return "las cuentas de plataforma se desactivan, no se eliminan"

        links = (
            (
                await session.execute(
                    select(TenantUser)
                    .where(TenantUser.admin_id == admin_id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        # Nadie deja un negocio sin propietario (misma guarda que `unlink_tenant`).
        for link in links:
            if link.role != "owner":
                continue
            otros = (
                (
                    await session.execute(
                        select(TenantUser.id)
                        .where(
                            TenantUser.tenant_id == link.tenant_id,
                            TenantUser.role == "owner",
                            TenantUser.admin_id != admin_id,
                        )
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            if not otros:
                return "ese negocio quedaría sin propietario: vincula otro antes"

        tenant_ids = [link.tenant_id for link in links]
        email_original = target.email
        motivo = (reason or "").strip()[:200] or None
        target.deleted_at = _ahora()
        target.deleted_by = actor.id
        # Una baja de dueño/tester puede revertirla ese negocio; la del master, solo el master.
        target.deleted_from_tenant_id = None if is_master else current_tenant_id
        target.deleted_links = [
            {"tenant_id": str(link.tenant_id), "role": link.role} for link in links
        ]
        target.deletion_reason = motivo
        target.active = False
        await revocar_sesiones(session, admin_id)
        await session.execute(
            update(PasswordResetToken)
            .where(
                PasswordResetToken.admin_id == admin_id,
                PasswordResetToken.used_at.is_(None),
            )
            .values(used_at=func.now())
        )
        await session.execute(delete(TenantUser).where(TenantUser.admin_id == admin_id))
        await session.execute(
            delete(AdminPermission).where(AdminPermission.admin_id == admin_id)
        )
        await session.execute(
            update(TenantInvitation)
            .where(
                TenantInvitation.admin_id == admin_id,
                TenantInvitation.estado == "pendiente",
            )
            .values(estado="revocada", token_nonce=None, responded_at=func.now())
        )

    # Fuera de la transacción: equipos y tokens de push viven bajo RLS por negocio.
    for tenant_id in tenant_ids:
        equipos: list[tuple[uuid.UUID, str | None]] = []
        try:
            async with tenant_scope(tenant_id), get_session() as session:
                ahora = _ahora()
                await session.execute(
                    update(PushToken)
                    .where(PushToken.admin_id == admin_id, PushToken.deleted_at.is_(None))
                    .values(deleted_at=ahora)
                )
                filas = (
                    (
                        await session.execute(
                            select(AccountDevice).where(
                                AccountDevice.admin_id == admin_id,
                                AccountDevice.deleted_at.is_(None),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for fila in filas:
                    fila.deleted_at = ahora
                    equipos.append((fila.id, fila.device_id))
        except Exception:
            log.warning(
                "baja_cuenta_equipos_fallo",
                tenant_id=str(tenant_id),
                admin_id=str(admin_id),
                exc_info=True,
            )
            continue
        try:
            from core.access.devices import invalidar_cuenta

            await invalidar_cuenta(tenant_id, admin_id, equipos)
        except Exception:
            log.warning(
                "baja_cuenta_invalidar_fallo",
                tenant_id=str(tenant_id),
                admin_id=str(admin_id),
                exc_info=True,
            )

    # El pack da de baja su perfil (Gestor de Cobranza) sin tocar sus registros ni carteras.
    for tenant_id in tenant_ids:
        for module in plugin_manager.list_modules():
            try:
                await module.on_collaborator_removed(tenant_id, admin_id)
            except Exception:
                log.warning(
                    "on_collaborator_removed_failed",
                    pack=module.id,
                    tenant_id=str(tenant_id),
                    exc_info=True,
                )

    audit(
        "delete_collaborator",
        actor.email,
        email_original,
        admin_id=str(admin_id),
        tenants=[str(t) for t in tenant_ids],
        reason=motivo,
    )
    return None


async def reactivate_collaborator(
    *,
    actor: Admin,
    admin_id: uuid.UUID,
    current_tenant_id: uuid.UUID | None = None,
) -> str | None:
    """Reactiva una cuenta eliminada (ADR-0198): la MISMA identidad, su correo y su historial.

    Restaura los vínculos que tenía al darse de baja (`deleted_links`): la misma cuenta vuelve
    a sus negocios con el mismo rol y el pack revive su perfil (p. ej. el `Gestor`), conservando
    carteras e historial. El master reactiva cualquiera; un dueño/tester solo las que dio de baja
    en su negocio activo y solo ese vínculo. Reactivar vuelve a ocupar cupo del plan.
    """
    is_master = actor.role == "master"

    async with get_session() as session:
        target = await session.get(Admin, admin_id, with_for_update=True)
        if target is None:
            return "admin no encontrado"
        if target.deleted_at is None:
            return "esa cuenta no está eliminada"
        if target.role in ROLES_DE_PLATAFORMA:
            return "las cuentas de plataforma no se reactivan desde Equipo"
        if not is_master and (
            current_tenant_id is None or target.deleted_from_tenant_id != current_tenant_id
        ):
            return "no puedes reactivar esa cuenta"
        previos = list(target.deleted_links or [])
        email = target.email

    restaurables: list[tuple[uuid.UUID, str]] = []
    for item in previos:
        try:
            tid = uuid.UUID(str(item.get("tenant_id")))
        except (TypeError, ValueError, AttributeError):
            continue
        rol = str(item.get("role") or "colaborador")
        if rol not in ("owner", "colaborador"):
            continue
        if not is_master and tid != current_tenant_id:
            continue
        restaurables.append((tid, rol))

    if restaurables:
        async with get_session() as session:
            existentes = set(
                (
                    await session.execute(
                        select(Tenant.id).where(
                            Tenant.id.in_([tid for tid, _rol in restaurables])
                        )
                    )
                )
                .scalars()
                .all()
            )
        restaurables = [(tid, rol) for tid, rol in restaurables if tid in existentes]

    # Reactivar vuelve a ocupar cupo en cada negocio donde vuelve como colaborador.
    for tenant_id, rol in restaurables:
        if rol != "colaborador":
            continue
        async with scope_del_negocio(tenant_id), get_session() as medida:
            from core.billing.enforcement import enforce_growth

            await enforce_growth(tenant_id, "colaboradores", session=medida)

    async with get_session() as session:
        target = await session.get(Admin, admin_id, with_for_update=True)
        if target is None:
            return "admin no encontrado"
        target.deleted_at = None
        target.deleted_by = None
        target.deleted_from_tenant_id = None
        target.deleted_links = None
        target.deletion_reason = None
        target.active = True
        for tenant_id, rol in restaurables:
            link = (
                await session.execute(
                    select(TenantUser).where(
                        TenantUser.admin_id == admin_id,
                        TenantUser.tenant_id == tenant_id,
                    )
                )
            ).scalar_one_or_none()
            if link is None:
                session.add(TenantUser(tenant_id=tenant_id, admin_id=admin_id, role=rol))

    for tenant_id, _rol in restaurables:
        for module in plugin_manager.list_modules():
            try:
                await module.on_collaborator_restored(tenant_id, admin_id)
            except Exception:
                log.warning(
                    "on_collaborator_restored_failed",
                    pack=module.id,
                    tenant_id=str(tenant_id),
                    exc_info=True,
                )
        try:
            from core.access.sesion import invalidar

            await invalidar(tenant_id, admin_id)
        except Exception:
            log.warning(
                "reactivar_cuenta_invalidar_fallo",
                tenant_id=str(tenant_id),
                admin_id=str(admin_id),
                exc_info=True,
            )

    audit(
        "reactivate_collaborator",
        actor.email,
        email,
        admin_id=str(admin_id),
        tenants=[str(t) for t, _ in restaurables],
    )
    return None


async def toggle_active(
    *, actor: Admin, admin_id: uuid.UUID, current_tenant_id: uuid.UUID | None = None
) -> str | None:
    is_master = actor.role == "master"
    if actor.id == admin_id:
        return "no puedes desactivar tu propio usuario"
    if not is_master and not await target_allowed_for_owner(
        admin_id, current_tenant_id, actor=actor
    ):
        return "no puedes modificar esa cuenta"
    async with get_session() as session:
        admin = await session.get(Admin, admin_id)
        if admin is None:
            return "admin no encontrado"
        if admin.deleted_at is not None:
            return CUENTA_ELIMINADA
        reactivar = not admin.active
        negocios = (
            list(
                (
                    await session.execute(
                        select(TenantUser.tenant_id).where(
                            TenantUser.admin_id == admin_id, TenantUser.role == "colaborador"
                        )
                    )
                ).scalars()
            )
            if reactivar and admin.role not in ROLES_DE_PLATAFORMA
            else []
        )
    for tenant_id in negocios:
        # Reactivar vuelve a ocupar cupo en cada negocio donde la cuenta es colaboradora (una
        # desactivada no cuenta, ADR-0142): por encima del tope, `QuotaExceeded` y la cuenta
        # sigue desactivada. Conservador: también para el master (subir el plan es la salida).
        async with scope_del_negocio(tenant_id), get_session() as medida:
            from core.billing.enforcement import enforce_growth

            await enforce_growth(tenant_id, "colaboradores", session=medida)
    async with get_session() as session:
        admin = await session.get(Admin, admin_id)
        if admin is None:
            return "admin no encontrado"
        admin.active = not admin.active
        if not admin.active:
            # Desactivar invalida las sesiones en la misma transacción: el siguiente request
            # responde 401 y, si el master la reactiva, la cuenta vuelve a entrar por el login
            # (sin resucitar tokens viejos).
            await revocar_sesiones(session, admin_id)
    return None


def audit(action: str, actor: str, target: str, **detail: Any) -> None:
    """Rastro de cambios de cuentas/RBAC (el AuditLog de negocio exige tenant_id)."""
    log.info("admin_rbac_change", action=action, actor=actor, target=target, **detail)


def _roles_declarados(module: Any) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for role in getattr(module, "collaborator_roles", []) or []:
        role_id = str(role.get("id") or "").strip()
        if role_id:
            out.append({"value": f"{module.id}:{role_id}", "label": str(role.get("label") or role_id)})
    return out


async def modulos_habilitados_del_negocio(tenant_id: uuid.UUID) -> set[str]:
    """Packs de negocio ACTIVOS en el negocio (#870): en su AgentSpec, no apagados por error
    (`disabled_plugins_for_tenant`) y con un especialista publicado que los cubre. Es la misma regla
    con la que el panel habilita cada módulo (`packs_con_especialista`): un pack que solo está en el
    spec, sin agente, se ve con candado y no aporta roles de colaborador.

    Los habilitados salen de `packs_del_negocio` (ADR-0206 §5); la condición del especialista sigue."""
    from core.agents.instalaciones_agente import packs_del_negocio
    from core.agents.instancias import packs_con_especialista

    async with tenant_scope(tenant_id):
        habilitados = await packs_del_negocio(tenant_id, con_core=False)
        if not habilitados:
            return set()
        apagados = await plugin_manager.disabled_plugins_for_tenant(tenant_id)
        async with get_session() as session:
            con_agente = await packs_con_especialista(session, tenant_id)
    return (habilitados - apagados) & con_agente


async def pack_collaborator_roles(tenant_id: uuid.UUID | None = None) -> list[dict[str, str]]:
    """Roles de colaborador que aportan los packs ACTIVOS del negocio (ADR-0066, #870)."""
    tenant_id = tenant_id or get_current_tenant_id()
    if tenant_id is None:
        return []
    activos = await modulos_habilitados_del_negocio(tenant_id)
    out: list[dict[str, str]] = []
    for module in plugin_manager.list_modules():
        if module.id in activos:
            out.extend(_roles_declarados(module))
    return out


ROL_DE_PACK_INACTIVO = "ese rol es de un módulo que no está activo en este negocio"


async def validar_pack_roles(values: list[str], tenant_id: uuid.UUID | None) -> str | None:
    """Error si algún rol de pack no lo ofrece hoy el negocio (#870): pack inactivo, rol que el pack
    no declara o alta sin negocio. Se llama ANTES de escribir nada; `apply_pack_roles` no valida
    (lo usan también los datos de prueba y el propio pack)."""
    if not values:
        return None
    if tenant_id is None:
        return ROL_DE_PACK_INACTIVO
    validos = {r["value"] for r in await pack_collaborator_roles(tenant_id)}
    return None if set(values) <= validos else ROL_DE_PACK_INACTIVO


def _modulo_del_rol(value: str) -> Any | None:
    """El pack instalado que declara ese rol (activo o no en el negocio), o None."""
    pack_id, _, role_id = value.partition(":")
    for module in plugin_manager.list_modules():
        if module.id == pack_id and any(r["value"] == value for r in _roles_declarados(module)):
            return module if role_id else None
    return None


async def revoke_pack_role(
    *, actor: Admin, admin_id: uuid.UUID, value: str, current_tenant_id: uuid.UUID | None
) -> str | None:
    """Quita a la cuenta un rol de pack en el negocio activo (#870): p. ej. el perfil de Gestor de
    Cobranza, para que vuelva a la política de Colaborador. El pack da de baja su perfil sin tocar
    registros ni carteras (`on_collaborator_role_removed`); volver a darle el rol revive el mismo.

    Vale aunque el pack ya no esté activo en el negocio: es justo el caso que hay que poder
    corregir. Un dueño/tester solo sobre colaboradores de su negocio activo; el master, sobre
    cualquier cuenta vinculada al negocio activo."""
    if current_tenant_id is None:
        return "no hay tenant activo"
    if actor.id == admin_id:
        return "no puedes cambiar tu propio perfil"
    module = _modulo_del_rol(value)
    if module is None:
        return "rol de pack inválido"
    async with get_session() as session:
        target = await session.get(Admin, admin_id)
        rol_en_negocio = (
            await session.execute(
                select(TenantUser.role).where(
                    TenantUser.admin_id == admin_id, TenantUser.tenant_id == current_tenant_id
                )
            )
        ).scalar_one_or_none()
    if target is not None and target.deleted_at is not None and (
        actor.role == "master" or target.deleted_from_tenant_id == current_tenant_id
    ):
        return CUENTA_ELIMINADA
    # Misma respuesta para una cuenta de otro negocio que para una inexistente.
    if target is None or target.deleted_at is not None or rol_en_negocio is None:
        return "admin no encontrado"
    if actor.role != "master" and (target.role in ROLES_DE_PLATAFORMA or rol_en_negocio != "colaborador"):
        return "no puedes cambiar esa cuenta"
    _, _, role_id = value.partition(":")
    try:
        async with tenant_scope(current_tenant_id):
            await module.on_collaborator_role_removed(current_tenant_id, admin_id, role_id)
    except Exception:
        log.warning(
            "on_collaborator_role_removed_failed", pack=module.id, tenant_id=str(current_tenant_id), exc_info=True
        )
        return "no se pudo quitar el perfil; intenta de nuevo"
    return None


# ------------------------------------------------------------------ perfiles de pack (ADR-0176)
PERFILES_TIMEOUT_S = 1.0


async def perfiles_de_pack(
    tenant_id: uuid.UUID,
    admin_ids: list[uuid.UUID],
    *,
    ver_detalle: Callable[[str], bool],
) -> dict[uuid.UUID, list[PackProfile]]:
    """Perfiles que los packs instalados tienen de estos colaboradores en el negocio (hook
    `collaborator_profiles`). Una llamada por pack con TODOS los ids (sin N+1), en paralelo y con un tope de
    `PERFILES_TIMEOUT_S` por pack: si uno falla o se pasa, el listado sale sin sus perfiles (`log.warning`).

    `ver_detalle(pack_id)` dice si quien pregunta ve el detalle de ese pack; si no, se conservan `pack`,
    `role_id`, `ref_id` y `etiqueta` y se descartan `resumen` y `edit`. Solo se aceptan ids pedidos."""
    if not admin_ids:
        return {}
    # Todos los packs instalados, no solo los habilitados en el negocio (#870): `rol_de_acceso` también
    # los consulta todos, así que un perfil que manda en el acceso tiene que verse (y poder quitarse)
    # en Equipo aunque el pack ya no esté activo.
    modulos = list(plugin_manager.list_modules())
    pedidos = set(admin_ids)

    async def pedir(modulo: Any) -> dict[uuid.UUID, list[PackProfile]]:
        try:
            async with tenant_scope(tenant_id):
                return await asyncio.wait_for(
                    modulo.collaborator_profiles(tenant_id, list(admin_ids)), PERFILES_TIMEOUT_S
                )
        except Exception:
            log.warning(
                "collaborator_profiles_fallo", pack=modulo.id, tenant_id=str(tenant_id), exc_info=True
            )
            return {}

    resultados = await asyncio.gather(*(pedir(m) for m in modulos))
    out: dict[uuid.UUID, list[PackProfile]] = {}
    for modulo, por_admin in zip(modulos, resultados, strict=True):
        detalle = ver_detalle(modulo.id)
        for admin_id, perfiles in por_admin.items():
            if admin_id not in pedidos:  # un pack no puede traer cuentas que no se pidieron
                continue
            for perfil in perfiles:
                if perfil.pack != modulo.id:
                    continue
                out.setdefault(admin_id, []).append(
                    perfil if detalle else perfil.model_copy(update={"resumen": None, "edit": None})
                )
    return out
