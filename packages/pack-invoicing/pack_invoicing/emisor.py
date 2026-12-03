"""Configuración del emisor del negocio y sus credenciales (ADR-0221 §6, HU-FAC-01).

Una fila por negocio en `pack_invoicing_settings`. Las credenciales del proveedor se sellan con AES-GCM y AAD
`pack_invoicing:<tenant_id>:<settings_id>`: un texto cifrado copiado a la fila de otro negocio no se descifra. La
«vista sin secretos» es un DTO de Python (`AjustesVista`), no una vista SQL: devuelve solo los últimos caracteres de
cada credencial (calculados al guardar) y nunca el secreto completo. Rotar es reenviar el secreto; un campo ausente
conserva el actual.

Nada se lee de `self.config` ni de `os.environ`, y no hay cachés de módulo con datos de un negocio: cada llamada pide la
fila al negocio del contexto (`tenant_scope`).
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from core.db.session import get_session
from core.shared.crypto import seal, unseal
from core.shared.tenant import get_current_tenant_id
from pack_invoicing.models import Ajustes

MODOS = ("aprobar", "automatico")
TIPOS_DOCUMENTO = ("nit", "cc", "ce")
PREFIJO_POR_DEFECTO = "CI"
PREFIJO_RESERVADO = "SIM"  # el simulado lleva su propio prefijo y contador (§7)
PLAZO_POR_DEFECTO = 72
MAX_CREDENCIALES = 20
# Columnas NOT NULL: un `null` explícito se rechaza con 422 en lugar de llegar a la base.
NO_NULOS = frozenset(
    {"enabled", "mode", "prefix", "vat_responsible", "vat_rate", "allow_final_consumer", "data_deadline_hours"}
)

_RE_PREFIJO = re.compile(r"^[A-Z0-9]{1,6}$")
_RE_NIT = re.compile(r"^\d{6,10}(-\d)?$")
_RE_CEDULA = re.compile(r"^[0-9A-Za-z]{5,12}$")
_RE_CORREO = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,24}$")
# El nombre del proveedor solo se valida por formato aquí: la lista de adaptadores llega con HU-FAC-02 (ADR-0221 §8).
_RE_PROVEEDOR = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
_RE_CLAVE_CREDENCIAL = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_CAMPOS_DE_TEXTO = {"legal_name": 160, "tax_regime": 80, "address": 240, "delivery_message": 500}


class AjustesInvalidos(ValueError):
    """Datos que no pasan la validación; `campos` nombra cada campo con su motivo (sin los valores)."""

    def __init__(self, campos: dict[str, str]) -> None:
        super().__init__("Datos de facturación inválidos.")
        self.campos = campos


class FaltanDatos(ValueError):
    """No se puede encender la facturación: `faltan` lista los campos pendientes."""

    def __init__(self, faltan: list[str]) -> None:
        super().__init__("Faltan datos para encender la facturación.")
        self.faltan = faltan


@dataclass(frozen=True)
class AjustesVista:
    """Lo que se puede mostrar de la configuración: sin credenciales, solo sus últimos caracteres."""

    id: uuid.UUID | None
    enabled: bool = False
    mode: str = "aprobar"
    tax_id_type: str | None = None
    tax_id: str | None = None
    legal_name: str | None = None
    tax_regime: str | None = None
    address: str | None = None
    billing_email: str | None = None
    prefix: str = PREFIJO_POR_DEFECTO
    vat_responsible: bool = False
    vat_rate: Decimal = Decimal("0")
    provider: str | None = None
    credential_hints: dict[str, str] = field(default_factory=dict)
    allow_final_consumer: bool = False
    data_deadline_hours: int = PLAZO_POR_DEFECTO
    delivery_message: str | None = None
    # Qué faltaría para encender (vacía = lista); el panel lo muestra sin que el dueño tenga que adivinar.
    missing: tuple[str, ...] = ()
    # `comprobante_interno` mientras no haya proveedor; `factura_electronica` con proveedor y credenciales.
    document_kind: str = "comprobante_interno"


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("facturación: usar dentro de tenant_scope()")
    return tenant_id


def _aad(tenant_id: uuid.UUID, ajustes_id: uuid.UUID) -> bytes:
    return f"pack_invoicing:{tenant_id}:{ajustes_id}".encode()


def _limpiar(texto: str, *, saltos: bool = False) -> str:
    """NFKC, sin caracteres de control, de formato, bidireccionales ni separadores de línea (ADR-0221 §9).

    Los saltos de línea solo se conservan donde el campo es un texto libre (`delivery_message`)."""
    normal = unicodedata.normalize("NFKC", texto)
    limpio = "".join(
        c
        for c in normal
        if (saltos and c == "\n") or unicodedata.category(c) not in {"Cc", "Cf", "Zl", "Zp"}
    )
    return limpio.strip()


def _pista(valor: str) -> str:
    """Los últimos caracteres de una credencial: lo único que se muestra. En un secreto corto no se muestra ninguno."""
    return f"…{valor[-4:]}" if len(valor) >= 12 else "…"


def faltantes(fila: Ajustes) -> list[str]:
    """Campos que impiden encender la facturación (vacía = se puede encender)."""
    faltan = [
        c
        for c in ("tax_id_type", "tax_id", "legal_name", "tax_regime", "address", "billing_email")
        if not (getattr(fila, c) or "").strip()
    ]
    if fila.provider and not fila.secretos_cifrados:
        faltan.append("credentials")
    return faltan


def _vista(fila: Ajustes) -> AjustesVista:
    con_proveedor = bool(fila.provider and fila.secretos_cifrados)
    return AjustesVista(
        id=fila.id,
        enabled=bool(fila.enabled),
        mode=fila.mode,
        tax_id_type=fila.tax_id_type,
        tax_id=fila.tax_id,
        legal_name=fila.legal_name,
        tax_regime=fila.tax_regime,
        address=fila.address,
        billing_email=fila.billing_email,
        prefix=fila.prefix,
        vat_responsible=bool(fila.vat_responsible),
        vat_rate=Decimal(str(fila.vat_rate)),
        provider=fila.provider,
        credential_hints=dict(fila.credential_hints or {}),
        allow_final_consumer=bool(fila.allow_final_consumer),
        data_deadline_hours=int(fila.data_deadline_hours),
        delivery_message=fila.delivery_message,
        missing=tuple(faltantes(fila)),
        document_kind="factura_electronica" if con_proveedor else "comprobante_interno",
    )


def _vacia() -> AjustesVista:
    """El negocio que nunca configuró nada: todo apagado y con lo que falta a la vista."""
    return AjustesVista(
        id=None,
        missing=("tax_id_type", "tax_id", "legal_name", "tax_regime", "address", "billing_email"),
    )


async def _fila(session, *, bloquear: bool = False) -> Ajustes | None:  # type: ignore[no-untyped-def]
    query = select(Ajustes).where(Ajustes.tenant_id == _tenant())
    if bloquear:
        query = query.with_for_update()
    return (await session.execute(query)).scalar_one_or_none()


async def obtener() -> AjustesVista:
    async with get_session() as session:
        fila = await _fila(session)
        return _vista(fila) if fila is not None else _vacia()


def _validar_documento(tipo: str | None, numero: str | None, errores: dict[str, str]) -> None:
    if numero is None:
        return
    if tipo is None:
        errores["tax_id_type"] = "requerido"
    elif tipo == "nit" and not _RE_NIT.fullmatch(numero):
        errores["tax_id"] = "formato"
    elif tipo in {"cc", "ce"} and not _RE_CEDULA.fullmatch(numero):
        errores["tax_id"] = "formato"


def _sin_control(texto: str) -> bool:
    return all(unicodedata.category(c) not in {"Cc", "Cf", "Zl", "Zp"} for c in texto)


def _validar_credenciales(credenciales: dict[str, str], errores: dict[str, str]) -> None:
    if not credenciales:
        errores["credentials"] = "vacio"
    elif len(credenciales) > MAX_CREDENCIALES:
        errores["credentials"] = "demasiadas"
    for clave, valor in credenciales.items():
        # Van a una cabecera HTTP del proveedor: sin saltos de línea ni caracteres de control (ni en la clave).
        if (
            not _RE_CLAVE_CREDENCIAL.fullmatch(clave)
            or not valor.strip()
            or len(valor) > 400
            or not _sin_control(valor)
        ):
            errores["credentials"] = "formato"
            break


async def _asegurar_fila(session, tenant_id: uuid.UUID) -> Ajustes:  # type: ignore[no-untyped-def]
    """La fila del negocio, bloqueada. La primera vez la crea con `ON CONFLICT DO NOTHING`: dos PUT simultáneos no
    chocan con `uq_pack_invoicing_settings_tenant` (un `IntegrityError` arrastraría los parámetros, con PII, a los logs)."""
    from sqlalchemy.dialects.postgresql import insert

    await session.execute(
        insert(Ajustes).values(id=uuid.uuid4(), tenant_id=tenant_id).on_conflict_do_nothing(index_elements=["tenant_id"])
    )
    fila = await _fila(session, bloquear=True)
    if fila is None:  # pragma: no cover - el INSERT de arriba garantiza la fila
        raise RuntimeError("facturación: no se pudo crear la configuración")
    return fila


async def guardar(
    cambios: dict[str, Any],
    *,
    credenciales: dict[str, str] | None = None,
    quitar_proveedor: bool = False,
) -> tuple[AjustesVista, list[str]]:
    """Crea o actualiza la configuración del negocio. Devuelve la vista y los NOMBRES de los campos que cambiaron.

    `cambios` solo trae campos presentes (un campo ausente conserva el actual). `credenciales` sustituye el conjunto
    sellado completo; si son idénticas a las guardadas no cuentan como cambio. `quitar_proveedor` (o `provider: null`)
    borra proveedor y credenciales: el negocio vuelve al comprobante interno. Cambiar de proveedor sin reenviar
    credenciales borra las del anterior: nunca se envían secretos de un proveedor a otro.
    """
    errores: dict[str, str] = {}
    tenant_id = _tenant()
    valores: dict[str, Any] = {}
    for campo, valor in cambios.items():
        if isinstance(valor, str):
            valor = _limpiar(valor, saltos=campo == "delivery_message")
            tope = _CAMPOS_DE_TEXTO.get(campo)
            if tope is not None and len(valor) > tope:
                errores[campo] = "largo"
            valor = valor or None
        # Después de limpiar: `""` y `"\u2028"` quedan en `None` y no pueden llegar a una columna NOT NULL.
        if valor is None and campo in NO_NULOS:
            errores[campo] = "requerido"
            continue
        valores[campo] = valor
    if "provider" in valores and valores["provider"] is None:
        del valores["provider"]
        quitar_proveedor = True

    if (m := valores.get("mode")) is not None and m not in MODOS:
        errores["mode"] = "valor"
    if (t := valores.get("tax_id_type")) is not None and t not in TIPOS_DOCUMENTO:
        errores["tax_id_type"] = "valor"
    if (c := valores.get("billing_email")) is not None and not _RE_CORREO.fullmatch(c):
        errores["billing_email"] = "formato"
    if (p := valores.get("prefix")) is not None:
        p = p.upper()
        valores["prefix"] = p
        if not _RE_PREFIJO.fullmatch(p) or p == PREFIJO_RESERVADO:
            errores["prefix"] = "formato"
    if (h := valores.get("data_deadline_hours")) is not None and not 1 <= int(h) <= 720:
        errores["data_deadline_hours"] = "rango"
    if (v := valores.get("vat_rate")) is not None and not Decimal("0") <= Decimal(str(v)) <= Decimal("100"):
        errores["vat_rate"] = "rango"
    if (pr := valores.get("provider")) is not None and not _RE_PROVEEDOR.fullmatch(pr):
        errores["provider"] = "formato"
    if quitar_proveedor and valores.get("provider") is not None:
        errores["provider"] = "conflicto"
    if credenciales is not None:
        if quitar_proveedor:
            errores["credentials"] = "conflicto"
        else:
            _validar_credenciales(credenciales, errores)

    async with get_session() as session:
        existia = await _fila(session) is not None
        fila = await _asegurar_fila(session, tenant_id)
        nueva = not existia
        if credenciales is not None and not quitar_proveedor and not (valores.get("provider") or fila.provider):
            errores["credentials"] = "sin_proveedor"
        tipo = valores.get("tax_id_type", fila.tax_id_type)
        _validar_documento(tipo, valores.get("tax_id", fila.tax_id), errores)
        if errores:
            raise AjustesInvalidos(errores)

        cambiados: list[str] = []
        proveedor_antes = fila.provider
        for campo, valor in valores.items():
            if nueva or getattr(fila, campo) != valor:
                setattr(fila, campo, valor)
                cambiados.append(campo)
        if quitar_proveedor:
            if proveedor_antes is not None or fila.secretos_cifrados is not None:
                cambiados += ["provider", "credentials"]
            fila.provider, fila.secretos_cifrados, fila.credential_hints = None, None, {}
        elif credenciales is not None:
            if credenciales != _descifrar(fila):
                fila.secretos_cifrados = seal(json.dumps(credenciales), _aad(tenant_id, fila.id))
                fila.credential_hints = {k: _pista(v) for k, v in credenciales.items()}
                cambiados.append("credentials")
        elif fila.provider != proveedor_antes and proveedor_antes is not None and fila.secretos_cifrados:
            # Otro proveedor sin credenciales nuevas: las del anterior no se le entregan al nuevo.
            fila.secretos_cifrados, fila.credential_hints = None, {}
            cambiados.append("credentials")

        if fila.enabled:
            faltan = faltantes(fila)
            if faltan:
                raise FaltanDatos(faltan)
        await session.flush()
        return _vista(fila), cambiados


def _descifrar(fila: Ajustes) -> dict[str, str]:
    if not fila.secretos_cifrados:
        return {}
    return json.loads(unseal(fila.secretos_cifrados, _aad(fila.tenant_id, fila.id)))


async def credenciales_del_proveedor() -> dict[str, str]:
    """Las credenciales en claro, SOLO para el adaptador que las usa (no se devuelven por la API ni se loguean)."""
    async with get_session() as session:
        fila = await _fila(session)
        return _descifrar(fila) if fila is not None else {}
