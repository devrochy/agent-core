"""Interfaz del proveedor de facturación y sus errores estables (ADR-0221 §8, HU-FAC-02).

Un adaptador traduce a este vocabulario; la capa superior solo ve códigos. **Ningún adaptador mete el cuerpo crudo del
proveedor** en una excepción, un log ni un campo guardado: la respuesta puede traer el nombre, el documento o el correo
del cliente, y `domain_events.last_error` o los logs los verían todos los negocios. Solo viajan el código, el estado
HTTP y el `provider_document_id`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from pack_invoicing.documento import Documento

CREDENCIALES_INVALIDAS = "credenciales_invalidas"
RESOLUCION_VENCIDA = "resolucion_vencida"
DATOS_CLIENTE_INVALIDOS = "datos_cliente_invalidos"
RECHAZO_DIAN = "rechazo_dian"
PROVEEDOR_NO_DISPONIBLE = "proveedor_no_disponible"
TIEMPO_AGOTADO = "tiempo_agotado"
PROVEEDOR_INCONSISTENTE = "proveedor_inconsistente"

CODIGOS = frozenset(
    {
        CREDENCIALES_INVALIDAS,
        RESOLUCION_VENCIDA,
        DATOS_CLIENTE_INVALIDOS,
        RECHAZO_DIAN,
        PROVEEDOR_NO_DISPONIBLE,
        TIEMPO_AGOTADO,
        PROVEEDOR_INCONSISTENTE,
    }
)
# Estos son rechazos definitivos del proveedor: la factura pasa a `rechazada`. Cualquier otro código deja `emitiendo`
# (reintento) o `requiere_revision`; nunca se marca `emitida` ni `rechazada` sin una respuesta.
RECHAZOS_DEFINITIVOS = frozenset({RECHAZO_DIAN, DATOS_CLIENTE_INVALIDOS, RESOLUCION_VENCIDA})

_RE_ID_PROVEEDOR = re.compile(r"[A-Za-z0-9._:-]{1,120}")
_RE_PREFIJO = re.compile(r"[A-Za-z0-9]{1,10}")
_RE_NUMERO = re.compile(r"[A-Za-z0-9._/-]{1,40}")


class ErrorProveedor(Exception):
    """Falla de un proveedor, ya traducida. `str(exc)` es SOLO el código: nada del cuerpo del proveedor."""

    def __init__(
        self, codigo: str, *, http_status: int | None = None, provider_document_id: str | None = None
    ) -> None:
        # Un código fuera del vocabulario cerrado es `proveedor_no_disponible`: la capa superior no ve texto libre.
        self.codigo = codigo if codigo in CODIGOS else PROVEEDOR_NO_DISPONIBLE
        self.http_status = http_status if isinstance(http_status, int) and 100 <= http_status <= 599 else None
        self.provider_document_id = (
            provider_document_id if provider_document_id and _RE_ID_PROVEEDOR.fullmatch(provider_document_id) else None
        )
        super().__init__(self.codigo)

    def __repr__(self) -> str:
        return f"ErrorProveedor(codigo={self.codigo!r}, http_status={self.http_status!r})"


@dataclass(frozen=True, slots=True)
class ResultadoEmision:
    """Lo que devuelve `emitir` o `consultar` cuando el documento existe y está aceptado."""

    provider_document_id: str
    number: str
    prefix: str | None = None
    # NIT del emisor que el proveedor registró: se compara con el del negocio (criterio «Documento ajeno»).
    emisor_tax_id: str | None = None


@dataclass(frozen=True, slots=True)
class ResultadoConsulta:
    """`consultar` por llave: `encontrado=False` es una respuesta válida («no tengo ese documento»)."""

    encontrado: bool
    resultado: ResultadoEmision | None = None


@dataclass(frozen=True, slots=True)
class ResultadoPrueba:
    """«Probar conexión»: solo dice si las credenciales sirven; no consume número ni crea documentos."""

    ok: bool
    codigo: str | None = None


@runtime_checkable
class FacturacionProvider(Protocol):
    """Lo que implementa un proveedor externo (y el simulado). El emisor interno NO es un adaptador (ADR-0221 §8)."""

    async def validar_credenciales(self) -> ResultadoPrueba:
        """De solo lectura. `credenciales_invalidas` se devuelve, no se lanza."""
        ...

    async def emitir(self, documento: Documento) -> ResultadoEmision:
        """Emite o lanza `ErrorProveedor`. Tras una respuesta perdida consulta por `documento.llave` antes de reenviar."""
        ...

    async def consultar(self, documento: Documento) -> ResultadoConsulta:
        """Busca por `documento.llave` y verifica que el emisor sea el del negocio (`proveedor_inconsistente`)."""
        ...

    async def descargar_pdf(self, provider_document_id: str) -> bytes: ...

    async def descargar_xml(self, provider_document_id: str) -> bytes: ...


def interpretar_emision(
    respuesta: Mapping[str, Any] | None, *, nit_del_negocio: str, http_status: int | None = None
) -> ResultadoEmision:
    """Convierte la respuesta ya decodificada de un proveedor en un resultado, o lanza `ErrorProveedor`.

    Estricto a propósito: un estado desconocido, un JSON sin los campos esperados, un número vacío o un documento de otro
    emisor NUNCA producen `emitida`. Lo desconocido cae en `proveedor_no_disponible` (la factura sigue `emitiendo`); un
    emisor distinto es `proveedor_inconsistente`. Los mensajes del proveedor no se leen ni se propagan."""
    if not isinstance(respuesta, Mapping):
        raise ErrorProveedor(PROVEEDOR_NO_DISPONIBLE, http_status=http_status)
    estado = respuesta.get("status")
    doc_id = respuesta.get("id")
    if estado != "accepted":
        # `rejected` es un rechazo con código propio; todo lo demás (incluido un estado nuevo) se reintenta.
        if estado == "rejected":
            raise ErrorProveedor(
                RECHAZO_DIAN, http_status=http_status, provider_document_id=doc_id if isinstance(doc_id, str) else None
            )
        raise ErrorProveedor(PROVEEDOR_NO_DISPONIBLE, http_status=http_status)
    numero = respuesta.get("number")
    if (
        not isinstance(doc_id, str)
        or not _RE_ID_PROVEEDOR.fullmatch(doc_id)
        or not isinstance(numero, str)
        or not _RE_NUMERO.fullmatch(numero.strip())
    ):
        raise ErrorProveedor(PROVEEDOR_NO_DISPONIBLE, http_status=http_status)
    nit = respuesta.get("issuer_tax_id")
    # Falla cerrado: sin el NIT del negocio no hay con qué comparar y el documento no se adopta.
    if (
        not nit_del_negocio
        or not isinstance(nit, str)
        or len(nit) > 40
        or nit.strip() != nit_del_negocio.strip()
    ):
        raise ErrorProveedor(PROVEEDOR_INCONSISTENTE, http_status=http_status, provider_document_id=doc_id)
    prefijo = respuesta.get("prefix")
    if prefijo is not None and (not isinstance(prefijo, str) or (prefijo and not _RE_PREFIJO.fullmatch(prefijo))):
        raise ErrorProveedor(PROVEEDOR_NO_DISPONIBLE, http_status=http_status)
    return ResultadoEmision(
        provider_document_id=doc_id, number=numero.strip(), prefix=prefijo or None, emisor_tax_id=nit.strip()
    )


class CredencialesOcultas(dict):  # type: ignore[type-arg]
    """Credenciales de un adaptador: un `dict` cuyo `repr` nunca muestra valores (los adaptadores las guardan así)."""

    def __repr__(self) -> str:
        return f"<credenciales ocultas: {len(self)} claves>"

    __str__ = __repr__
