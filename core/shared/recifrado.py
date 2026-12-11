"""Re-cifrado de los secretos guardados con otra clave (HU-ARCH-43, ADR-0027).

`seal()` cifra siempre con `TOKEN_ACTIVE_KEY_ID` y `unseal()` lee cualquier `key_id` que siga en
`TOKEN_MASTER_KEYS`, pero una fila que nadie vuelve a guardar conserva su clave vieja para siempre. Este
módulo recorre TODAS las columnas cifradas y las pasa a la clave activa, para poder retirar la vieja.

El registro `COLUMNAS` es explícito y no se descubre por el esquema: el AAD cambia por columna y adivinarlo
dejaría filas ilegibles. `tests/test_recifrado.py` falla si aparece una columna cifrada que no está aquí.

Nunca se escribe ni se loguea un valor: solo tabla, id de fila y clase de la excepción.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text

from core.config import get_settings
from core.shared.crypto import seal, unseal
from core.shared.logger import get_logger

log = get_logger(__name__)

_PREFIJO_GCM = "gcm:v1:"
LEGADO = "fernet-legado"
DESCONOCIDA = "desconocida"


def clave_de(valor: str) -> str:
    """`key_id` con el que está cifrado un valor `gcm:v1:<key_id>:...`; `fernet-legado` si no lleva prefijo."""
    if not valor.startswith(_PREFIJO_GCM):
        return LEGADO
    partes = valor[len(_PREFIJO_GCM) :].split(":")
    # Un valor mal formado (sin iv ni texto) no debe colar su contenido como si fuera un `key_id`.
    return partes[0] if len(partes) >= 3 and partes[0] else DESCONOCIDA


def _aad_vacio(_fila: dict[str, Any]) -> bytes:
    return b""


def _aad_instalacion(fila: dict[str, Any]) -> bytes:
    from core.agents.secretos import aad_instalacion

    return aad_instalacion(fila["tenant_id"], fila["id"])


def _aad_facturacion(fila: dict[str, Any]) -> bytes:
    from pack_invoicing.emisor import _aad

    return _aad(fila["tenant_id"], fila["id"])


def _aad_cuenta_de_pago(fila: dict[str, Any]) -> bytes:
    from pack_payments.cuentas import _aad

    return _aad(fila["tenant_id"], fila["id"])


@dataclass(frozen=True)
class ColumnaCifrada:
    tabla: str
    columna: str
    pk: tuple[str, ...]
    aad: Callable[[dict[str, Any]], bytes]


# `SecretBox` (AAD vacío) en los primeros siete; AAD por fila en los otros tres.
COLUMNAS: tuple[ColumnaCifrada, ...] = (
    ColumnaCifrada("app_settings", "llm_api_key_encrypted", ("id",), _aad_vacio),
    ColumnaCifrada("app_settings", "audio_api_key_encrypted", ("id",), _aad_vacio),
    ColumnaCifrada("app_settings", "vision_api_key_encrypted", ("id",), _aad_vacio),
    ColumnaCifrada("channel_connections", "credentials_encrypted", ("id",), _aad_vacio),
    ColumnaCifrada("lead_settings", "config_encrypted", ("tenant_id",), _aad_vacio),
    ColumnaCifrada("plugin_configs", "config_encrypted", ("plugin_id", "tenant_id"), _aad_vacio),
    ColumnaCifrada("waweb_sessions", "creds_encrypted", ("id",), _aad_vacio),
    ColumnaCifrada("pack_installations", "config_encrypted", ("id",), _aad_instalacion),
    ColumnaCifrada("pack_invoicing_settings", "secretos_cifrados", ("id",), _aad_facturacion),
    ColumnaCifrada("pack_payments_accounts", "secretos_cifrados", ("id",), _aad_cuenta_de_pago),
)

# Etiqueta de la custodia de tokens de Meta en los informes (su tabla vive en `meta_token_store`).
TOKENS_META = "tokens_meta"


@dataclass
class Conteo:
    """Resultado de una tabla o columna. `por_clave` cuenta las filas por la clave que tenían AL EMPEZAR."""

    nombre: str
    total: int = 0
    al_dia: int = 0
    migradas: int = 0  # con --apply: re-cifradas; sin él: las que se re-cifrarían
    fallidas: int = 0
    cambiadas: int = 0  # alguien las guardó mientras corría el script: se reintentan en otra pasada
    ausente: bool | None = None  # la tabla no existe (el pack no está instalado): no hay filas que re-cifrar
    por_clave: Counter[str] = field(default_factory=Counter)
    fallos: list[str] = field(default_factory=list)  # `id (ClaseDeExcepcion)`, sin valores

    def sumar(self, otro: Conteo) -> None:
        self.total += otro.total
        self.al_dia += otro.al_dia
        self.migradas += otro.migradas
        self.fallidas += otro.fallidas
        self.cambiadas += otro.cambiadas
        self.por_clave.update(otro.por_clave)
        self.fallos.extend(otro.fallos)
        self.ausente = otro.ausente if self.ausente is None else bool(self.ausente and otro.ausente)


def clave_activa() -> str:
    activa = get_settings().token_active_key_id
    if not activa:
        raise RuntimeError("TOKEN_ACTIVE_KEY_ID no configurada: no hay a qué clave re-cifrar")
    return activa


def recifrar_valor(valor: str, aad: bytes) -> str:
    """Descifra con la clave que corresponda y cifra de nuevo con la activa. Comprueba que el resultado
    se lee antes de devolverlo."""
    plano = unseal(valor, aad)
    nuevo = seal(plano, aad)
    if unseal(nuevo, aad) != plano:  # pragma: no cover - defensa: GCM ya autentica
        raise RuntimeError("el valor re-cifrado no coincide")
    return nuevo


async def recifrar_columna(col: ColumnaCifrada, tenant_id: uuid.UUID, *, aplicar: bool) -> Conteo:
    """Re-cifra una columna de UN negocio (el llamador está dentro de su `tenant_scope`: RLS).
    Incluye filas borradas o inactivas: siguen guardando texto cifrado."""
    from core.db.session import get_session
    from core.shared.tenant import exigir_tenant_scope

    exigir_tenant_scope(tenant_id, "recifrado")  # fuera de scope la RLS daría 0 filas y un falso «todo al día»
    conteo = Conteo(f"{col.tabla}.{col.columna}")
    activa = clave_activa()
    columnas = list(dict.fromkeys(["tenant_id", *col.pk, col.columna]))
    select_sql = text(
        f"SELECT {', '.join(columnas)} FROM {col.tabla} "
        f"WHERE tenant_id = :tenant AND {col.columna} IS NOT NULL AND {col.columna} <> ''"
    )
    where_pk = " AND ".join(f"{c} = :pk_{c}" for c in col.pk)
    update_sql = text(
        f"UPDATE {col.tabla} SET {col.columna} = :nuevo WHERE tenant_id = :tenant AND {where_pk} AND {col.columna} = :viejo"
    )
    async with get_session() as session:
        if (await session.execute(text("SELECT to_regclass(:tabla)"), {"tabla": col.tabla})).scalar() is None:
            conteo.ausente = True
            return conteo
        filas = [dict(f._mapping) for f in (await session.execute(select_sql, {"tenant": tenant_id})).all()]
        for fila in filas:
            valor = fila[col.columna]
            conteo.total += 1
            origen = clave_de(valor)
            conteo.por_clave[origen] += 1
            if origen == activa:
                conteo.al_dia += 1
                continue
            ident = "/".join(str(fila[c]) for c in col.pk)
            try:
                nuevo = recifrar_valor(valor, col.aad(fila))
            except Exception as exc:
                conteo.fallidas += 1
                conteo.fallos.append(f"{col.tabla}.{col.columna} {ident} ({type(exc).__name__})")
                log.warning(
                    "recifrado_fila_fallida",
                    tabla=col.tabla,
                    columna=col.columna,
                    fila=ident,
                    error=type(exc).__name__,
                )
                continue
            if not aplicar:
                conteo.migradas += 1
                continue
            parametros = {f"pk_{c}": fila[c] for c in col.pk} | {"tenant": tenant_id, "nuevo": nuevo, "viejo": valor}
            resultado = await session.execute(update_sql, parametros)
            if resultado.rowcount == 1:  # type: ignore[attr-defined]
                conteo.migradas += 1
            else:
                conteo.cambiadas += 1
    return conteo


async def recifrar_negocio(tenant_id: uuid.UUID, *, aplicar: bool) -> list[Conteo]:
    """Todas las columnas y los tokens de Meta de un negocio."""
    from core.gateway.meta_token_store import recifrar_tokens
    from core.shared.tenant import tenant_scope

    resultados: list[Conteo] = []
    async with tenant_scope(tenant_id):
        for col in COLUMNAS:
            resultados.append(await recifrar_columna(col, tenant_id, aplicar=aplicar))
        resultados.append(await recifrar_tokens(tenant_id, aplicar=aplicar))
    return resultados


async def ids_de_negocios() -> list[uuid.UUID]:
    """Todos los negocios (la tabla `tenants` no lleva RLS), también los suspendidos."""
    from core.db.session import get_session

    async with get_session() as session:
        return [fila[0] for fila in (await session.execute(text("SELECT id FROM tenants ORDER BY id"))).all()]


async def recifrar_todo(*, aplicar: bool, tenant_id: uuid.UUID | None = None) -> dict[str, Conteo]:
    """Recorre negocio por negocio (una transacción por columna y negocio) y suma por tabla."""
    existentes = await ids_de_negocios()
    if tenant_id is not None and tenant_id not in existentes:
        raise ValueError("el negocio indicado no existe")
    ids = [tenant_id] if tenant_id is not None else existentes
    total: dict[str, Conteo] = {}
    for tid in ids:
        for conteo in await recifrar_negocio(tid, aplicar=aplicar):
            total.setdefault(conteo.nombre, Conteo(conteo.nombre)).sumar(conteo)
    return total
