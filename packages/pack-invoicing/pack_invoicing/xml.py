"""XML del documento simulado (HU-FAC-02): serializador con escape, sin DTD ni entidades.

Es un XML propio de pruebas, no el UBL de la DIAN: el XML legal lo produce el proveedor real. Se arma con
`xml.etree.ElementTree` (que escapa texto y atributos) y nunca por concatenación de cadenas.
"""

from __future__ import annotations

from xml.etree import (
    ElementTree as ET,
)

from pack_invoicing.documento import Documento, Parte, limpio


def _parte(raiz: ET.Element, nombre: str, p: Parte) -> None:
    nodo = ET.SubElement(raiz, nombre)
    for campo, valor in (
        ("tax_id_type", p.tax_id_type),
        ("tax_id", p.tax_id),
        ("name", p.name),
        ("tax_regime", p.tax_regime),
        ("address", p.address),
        ("email", p.email),
    ):
        ET.SubElement(nodo, campo).text = limpio(valor)


def generar_xml(doc: Documento) -> bytes:
    raiz = ET.Element("documento", {"tipo": limpio(doc.document_type), "moneda": limpio(doc.currency)})
    ET.SubElement(raiz, "prefijo").text = limpio(doc.prefix)
    ET.SubElement(raiz, "numero").text = limpio(doc.number)
    ET.SubElement(raiz, "fecha").text = limpio(doc.issued_at)
    _parte(raiz, "emisor", doc.emisor)
    _parte(raiz, "cliente", doc.cliente)
    detalle = ET.SubElement(raiz, "renglones")
    for r in doc.renglones:
        nodo = ET.SubElement(detalle, "renglon")
        ET.SubElement(nodo, "descripcion").text = limpio(r.description)
        ET.SubElement(nodo, "cantidad").text = str(r.quantity)
        ET.SubElement(nodo, "precio_unitario").text = str(r.unit_price)
        ET.SubElement(nodo, "total").text = str(r.line_total)
    for campo, valor in (("subtotal", doc.subtotal), ("descuento", doc.discount), ("iva", doc.tax), ("total", doc.total)):
        ET.SubElement(raiz, campo).text = str(valor)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(raiz, encoding="utf-8")
