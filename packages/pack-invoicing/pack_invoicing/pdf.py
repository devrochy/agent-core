"""PDF del comprobante interno y del documento simulado, sin dependencias (ADR-0221 §15, HU-FAC-02).

El contenido se arma aquí como líneas de texto; el dibujo es el PDF mínimo de `core/shared/pdf_texto.py`.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from core.shared.pdf_texto import partir, pdf_de_lineas
from core.shared.tiempo_negocio import a_local, zona
from pack_invoicing.datos_cliente import CONSUMIDOR_FINAL
from pack_invoicing.documento import (
    COMPROBANTE_INTERNO,
    LEYENDA_INTERNO,
    MARCA_SIMULADO,
    SIMULADO,
    Documento,
    Parte,
    limpio,
)


def _dinero(valor: Decimal, moneda: str) -> str:
    """`$ 21.000`; con centavos si los hay (`$ 21.000,50`). Otra moneda lleva su código al final."""
    centavos = 2 if moneda != "COP" or valor % 1 else 0
    cifra = f"{valor:,.{centavos}f}".translate(str.maketrans(",.", ".,"))
    return f"$ {cifra}" if moneda == "COP" else f"{cifra} {limpio(moneda)}"


def _fecha(doc: Documento) -> str:
    """`28/12/2026 19:29` en la zona del negocio: en UTC, una venta de la noche saldría con el día siguiente."""
    try:
        instante = datetime.fromisoformat(doc.issued_at)
    except ValueError:
        return limpio(doc.issued_at)
    return a_local(instante, zona(doc.zona)).strftime("%d/%m/%Y %H:%M")


def _parte(titulo: str, p: Parte) -> list[str]:
    documento = " ".join(x for x in (limpio(p.tax_id_type).upper(), limpio(p.tax_id)) if x)
    lineas = [titulo, f"  {limpio(p.name)}"]
    regimen = None if p.tax_regime == CONSUMIDOR_FINAL["tax_regime"] else p.tax_regime  # un código interno: el nombre ya lo dice
    for etiqueta, valor in (("Documento", documento), ("Régimen", regimen), ("Dirección", p.address), ("Correo", p.email)):
        if limpio(valor):
            lineas.append(f"  {etiqueta}: {limpio(valor)}")
    return lineas


def lineas_del_documento(doc: Documento) -> list[str]:
    """El contenido del PDF como líneas de texto (separado del dibujo para poder probarlo)."""
    etiqueta = f"{doc.prefix}-{doc.number}" if doc.prefix and doc.number else (doc.number or "")
    lineas: list[str] = []
    if doc.document_type == COMPROBANTE_INTERNO:
        lineas += [LEYENDA_INTERNO.upper(), "Comprobante interno de venta", ""]
    elif doc.document_type == SIMULADO:
        lineas += [MARCA_SIMULADO, "Documento de prueba", ""]
    else:
        lineas += ["Factura de venta", ""]
    lineas += [f"Número: {etiqueta}", f"Fecha: {_fecha(doc)}", ""]
    lineas += [*_parte("Emisor", doc.emisor), "", *_parte("Cliente", doc.cliente), ""]
    lineas.append("Detalle")
    for r in doc.renglones:
        lineas += partir(f"  {limpio(r.description)}")
        lineas.append(f"      {r.quantity} x {_dinero(r.unit_price, doc.currency)} = {_dinero(r.line_total, doc.currency)}")
    lineas.append("")
    lineas.append(f"Subtotal: {_dinero(doc.subtotal, doc.currency)}")
    if doc.discount:
        lineas.append(f"Descuento: {_dinero(doc.discount, doc.currency)}")
    if doc.tax:
        lineas.append(f"IVA: {_dinero(doc.tax, doc.currency)}")
    lineas.append(f"TOTAL: {_dinero(doc.total, doc.currency)}")
    if doc.document_type == COMPROBANTE_INTERNO:
        lineas += ["", LEYENDA_INTERNO]
    return [parte for linea in lineas for parte in (partir(linea) if linea else [""])]


def generar_pdf(doc: Documento) -> bytes:
    """El PDF del documento. Un comprobante interno lleva la leyenda; un simulado, la marca de agua «PRUEBA – SIN VALOR»."""
    return pdf_de_lineas(lineas_del_documento(doc), marca=MARCA_SIMULADO if doc.document_type == SIMULADO else None)
