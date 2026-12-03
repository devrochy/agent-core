"""Adaptador simulado: el ciclo completo sin contratar a nadie (ADR-0221 §7, HU-FAC-02).

Solo existe donde `simulado_permitido()` (core) es verdadero; la fábrica lo rechaza en cualquier otro ambiente aunque el
negocio lo pida. Todo documento lleva `document_type = simulado`, la marca «PRUEBA – SIN VALOR» y numera con el prefijo
y el contador propios `SIM`. No sale a red.

El número se toma en el momento de emitir, así que quien llama (HU-FAC-03) emite dentro de la transacción que pasa la
factura a `emitida`: si esa transacción no se confirma, el número tampoco. El adaptador no guarda nada entre llamadas
(sin caché de módulo): el `provider_document_id` sale de la llave, y `consultar` siempre contesta «no encontrado» porque
no hay un proveedor del otro lado que haya podido recibir el documento.
"""

from __future__ import annotations

import dataclasses
import hashlib

from pack_invoicing.documento import PREFIJO_SIMULADO, SIMULADO, Documento
from pack_invoicing.interno import emitir_simulado_numerado
from pack_invoicing.pdf import generar_pdf
from pack_invoicing.providers.base import (
    CREDENCIALES_INVALIDAS,
    PROVEEDOR_NO_DISPONIBLE,
    RECHAZO_DIAN,
    CredencialesOcultas,
    ErrorProveedor,
    ResultadoConsulta,
    ResultadoEmision,
    ResultadoPrueba,
)
from pack_invoicing.xml import generar_xml

NOMBRE = "simulado"
# Claves de prueba que fuerzan un resultado al emitir (HU-QA-23): el ciclo manual necesita ver un rechazo y un proveedor
# que no responde sin esperar a que ocurran de verdad. Para el resto de las pruebas, cualquier otra clave sirve.
CLAVE_RECHAZO = "rechazo"
CLAVE_CAIDO = "caido"


class ProveedorSimulado:
    """Implementa `FacturacionProvider`. Las credenciales de prueba: cualquier `api_key`, salvo `invalida` (no las acepta),
    `rechazo` (las acepta, pero cada emisión se rechaza como la DIAN: definitivo) y `caido` (las acepta, pero el proveedor
    «no responde» al emitir: se reintenta hasta `requiere_revision`)."""

    def __init__(self, credenciales: dict[str, str] | None = None, *, session=None) -> None:  # type: ignore[no-untyped-def]
        self._credenciales = CredencialesOcultas(credenciales or {})
        self._session = session

    def __repr__(self) -> str:
        return f"ProveedorSimulado({self._credenciales!r})"

    def _validas(self) -> bool:
        clave = self._credenciales.get("api_key", "")
        return bool(clave.strip()) and clave.strip().lower() != "invalida"

    async def validar_credenciales(self) -> ResultadoPrueba:
        return ResultadoPrueba(ok=True) if self._validas() else ResultadoPrueba(ok=False, codigo=CREDENCIALES_INVALIDAS)

    async def emitir(self, documento: Documento) -> ResultadoEmision:
        if documento.document_type != SIMULADO:
            raise ErrorProveedor("proveedor_inconsistente")
        if not self._validas():
            raise ErrorProveedor(CREDENCIALES_INVALIDAS)
        clave = self._credenciales.get("api_key", "").strip().lower()
        if clave == CLAVE_RECHAZO:
            raise ErrorProveedor(RECHAZO_DIAN)
        if clave == CLAVE_CAIDO:
            raise ErrorProveedor(PROVEEDOR_NO_DISPONIBLE)
        emitido = await emitir_simulado_numerado(documento, session=self._session)
        return ResultadoEmision(
            provider_document_id="sim-" + hashlib.sha256(documento.llave.encode()).hexdigest()[:24],
            number=str(emitido.numero),
            prefix=PREFIJO_SIMULADO,
            emisor_tax_id=documento.emisor.tax_id,
        )

    async def consultar(self, documento: Documento) -> ResultadoConsulta:
        return ResultadoConsulta(encontrado=False)

    async def descargar_pdf(self, provider_document_id: str) -> bytes:
        raise ErrorProveedor("proveedor_no_disponible")  # el simulado entrega el PDF al emitir (ver `documentos`)

    async def descargar_xml(self, provider_document_id: str) -> bytes:
        raise ErrorProveedor("proveedor_no_disponible")

    @staticmethod
    def archivos(documento: Documento, resultado: ResultadoEmision) -> tuple[bytes, bytes]:
        """PDF y XML del documento simulado ya numerado (los guarda el servicio de emisión)."""
        numerado = dataclasses.replace(documento, prefix=PREFIJO_SIMULADO, number=resultado.number)
        return generar_pdf(numerado), generar_xml(numerado)
