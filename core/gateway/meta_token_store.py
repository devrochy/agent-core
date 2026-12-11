"""Custodia cifrada de tokens de Meta (`meta_private.meta_tokens`).

Único módulo del repo que debe importar `MetaToken` o tocar el schema
`meta_private` -- verificado por `tests/test_meta_token_store_aislado.py`
(grep estático). El AAD ata cada fila a su tenant+conexión+tipo de token:
moverla a otro tenant, o leerla con otra conexión/kind, hace fallar la
autenticación AES-GCM en vez de devolver un secreto ajeno en silencio.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from core.db.models import MetaToken
from core.db.session import get_session
from core.shared.crypto import seal_parts, token_fingerprint, unseal_parts
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id

if TYPE_CHECKING:
    from core.shared.recifrado import Conteo

log = get_logger(__name__)


def _aad(tenant_id: uuid.UUID, connection_id: uuid.UUID, kind: str) -> bytes:
    return f"{tenant_id}:{connection_id}:{kind}".encode()


async def put_token(
    connection_id: uuid.UUID,
    kind: str,
    subject_id: str,
    token: str,
    *,
    scopes: list[str] | None = None,
    expires_at: datetime | None = None,
    tenant_id: uuid.UUID | None = None,
) -> None:
    """Cifra y guarda un token. Upsert real (`ON CONFLICT ... DO UPDATE` sobre
    el UNIQUE(connection_id, kind, subject_id)) -- nunca un INSERT duplicado
    ni un DELETE+INSERT con ventana de carrera."""
    tid = tenant_id if tenant_id is not None else get_current_tenant_id()
    ciphertext, iv, auth_tag, key_id = seal_parts(token.encode(), aad=_aad(tid, connection_id, kind))

    async with get_session() as session:
        stmt = pg_insert(MetaToken).values(
            id=uuid.uuid4(),
            tenant_id=tid,
            connection_id=connection_id,
            kind=kind,
            subject_id=subject_id,
            ciphertext=ciphertext,
            iv=iv,
            auth_tag=auth_tag,
            key_id=key_id,
            token_hash=token_fingerprint(token),
            scopes=scopes or [],
            expires_at=expires_at,
        )
        stmt = stmt.on_conflict_do_update(
            constraint="uq_meta_tokens_connection_kind_subject",
            set_={
                "ciphertext": stmt.excluded.ciphertext,
                "iv": stmt.excluded.iv,
                "auth_tag": stmt.excluded.auth_tag,
                "key_id": stmt.excluded.key_id,
                "token_hash": stmt.excluded.token_hash,
                "scopes": stmt.excluded.scopes,
                "expires_at": stmt.excluded.expires_at,
                "revoked_at": None,
            },
        )
        await session.execute(stmt)


async def get_token(
    connection_id: uuid.UUID,
    kind: str,
    subject_id: str,
    *,
    tenant_id: uuid.UUID | None = None,
    respect_expiry: bool = False,
) -> str | None:
    """Descifra y devuelve el token, o None si no existe/fue revocado. Con `respect_expiry`, un token cuyo
    `expires_at` ya pasó también es None (los de vida corta: el del usuario del alta, el de Instagram Login)."""
    tid = tenant_id if tenant_id is not None else get_current_tenant_id()
    async with get_session() as session:
        row = (
            await session.execute(
                select(MetaToken).where(
                    # Filtro explícito además de RLS y del AAD: el webhook elige con esta
                    # lectura el secreto de cada grupo (ADR-0126).
                    MetaToken.tenant_id == tid,
                    MetaToken.connection_id == connection_id,
                    MetaToken.kind == kind,
                    MetaToken.subject_id == subject_id,
                    MetaToken.revoked_at.is_(None),
                )
            )
        ).scalar_one_or_none()
    if row is None:
        return None
    if respect_expiry and row.expires_at is not None and row.expires_at <= datetime.now(row.expires_at.tzinfo):
        return None
    plaintext = unseal_parts(row.ciphertext, row.iv, row.auth_tag, row.key_id, aad=_aad(tid, connection_id, kind))
    return plaintext.decode()


async def get_token_expires_at(
    connection_id: uuid.UUID, kind: str, subject_id: str, *, tenant_id: uuid.UUID | None = None
) -> datetime | None:
    """Expiración del token (o `None` si no expira/no existe). NO descifra el
    token -- solo lee `expires_at` para avisar en el panel."""
    tid = tenant_id if tenant_id is not None else get_current_tenant_id()
    async with get_session() as session:
        row = (
            await session.execute(
                select(MetaToken).where(
                    MetaToken.tenant_id == tid,
                    MetaToken.connection_id == connection_id,
                    MetaToken.kind == kind,
                    MetaToken.subject_id == subject_id,
                    MetaToken.revoked_at.is_(None),
                )
            )
        ).scalar_one_or_none()
    return row.expires_at if row is not None else None


async def revoke_token(
    connection_id: uuid.UUID, kind: str, subject_id: str, *, tenant_id: uuid.UUID | None = None
) -> None:
    """`tenant_id` explícito por consistencia con put_token/get_token (defensa en
    profundidad más allá de RLS, aunque acá no hay AAD que verificar -- revocar
    no descifra nada). Si no encuentra la fila, lo loguea: un "no se pudo
    revocar" silencioso es peor que un log de más (a diferencia de `get_token`,
    donde "no existe" es un resultado normal y esperado)."""
    from datetime import UTC

    tid = tenant_id if tenant_id is not None else get_current_tenant_id()
    async with get_session() as session:
        row = (
            await session.execute(
                select(MetaToken).where(
                    MetaToken.tenant_id == tid,
                    MetaToken.connection_id == connection_id,
                    MetaToken.kind == kind,
                    MetaToken.subject_id == subject_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            log.warning(
                "meta_token_revoke_not_found",
                connection_id=str(connection_id),
                kind=kind,
                subject_id=subject_id,
            )
            return
        row.revoked_at = datetime.now(UTC)


async def revoke_all_for_connection(connection_id: uuid.UUID, *, tenant_id: uuid.UUID) -> int:
    """Revoca (`revoked_at`) todos los tokens vigentes de una conexión: el borrado lógico
    de la conexión (ADR-0122). No borra filas ni descifra nada. Devuelve cuántos revocó."""
    from datetime import UTC

    from sqlalchemy import update

    async with get_session() as session:
        result = await session.execute(
            update(MetaToken)
            .where(
                MetaToken.tenant_id == tenant_id,
                MetaToken.connection_id == connection_id,
                MetaToken.revoked_at.is_(None),
            )
            .values(revoked_at=datetime.now(UTC))
        )
    return int(getattr(result, "rowcount", 0) or 0)


async def recifrar_tokens(tenant_id: uuid.UUID, *, aplicar: bool) -> Conteo:
    """Pasa los tokens del negocio a la clave activa (HU-ARCH-43). Incluye los revocados y vencidos: siguen
    guardando texto cifrado. Se descifra con el AAD de cada fila; el UPDATE solo escribe si el cifrado no
    cambió entre la lectura y la escritura. El llamador está dentro del `tenant_scope` del negocio."""
    from sqlalchemy import update

    from core.shared.recifrado import Conteo, clave_activa
    from core.shared.tenant import exigir_tenant_scope

    exigir_tenant_scope(tenant_id, "recifrado")  # fuera de scope la RLS daría 0 filas y un falso «todo al día»
    conteo = Conteo("tokens_meta")
    activa = clave_activa()
    async with get_session() as session:
        filas = (await session.execute(select(MetaToken).where(MetaToken.tenant_id == tenant_id))).scalars().all()
        for fila in filas:
            conteo.total += 1
            conteo.por_clave[fila.key_id] += 1
            if fila.key_id == activa:
                conteo.al_dia += 1
                continue
            try:
                aad = _aad(fila.tenant_id, fila.connection_id, fila.kind)
                plano = unseal_parts(fila.ciphertext, fila.iv, fila.auth_tag, fila.key_id, aad=aad)
                ciphertext, iv, auth_tag, key_id = seal_parts(plano, aad=aad)
                if unseal_parts(ciphertext, iv, auth_tag, key_id, aad=aad) != plano:  # pragma: no cover
                    raise RuntimeError("el valor re-cifrado no coincide")
            except Exception as exc:
                conteo.fallidas += 1
                conteo.fallos.append(f"tokens_meta {fila.id} ({type(exc).__name__})")
                log.warning(
                    "recifrado_fila_fallida",
                    tabla="tokens_meta",
                    fila=str(fila.id),
                    error=type(exc).__name__,
                )
                continue
            if not aplicar:
                conteo.migradas += 1
                continue
            resultado = await session.execute(
                update(MetaToken)
                .where(
                    MetaToken.id == fila.id,
                    MetaToken.ciphertext == fila.ciphertext,
                    MetaToken.key_id == fila.key_id,
                )
                .values(ciphertext=ciphertext, iv=iv, auth_tag=auth_tag, key_id=key_id)
            )
            if resultado.rowcount == 1:  # type: ignore[attr-defined]
                conteo.migradas += 1
            else:
                conteo.cambiadas += 1
    return conteo
