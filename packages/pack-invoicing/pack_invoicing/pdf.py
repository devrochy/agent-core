"""PDF del comprobante interno y del documento simulado, sin dependencias (ADR-0221 §15, HU-FAC-02).

Un PDF mínimo y válido (texto con la fuente base Helvetica, codificación WinAnsi) escrito a mano: así la imagen no
exige librerías ni paquetes del sistema y el resultado es determinista. El texto del documento es dato no confiable:
cada cadena sale escapada como cadena PDF (`\\`, `(`, `)`) y los caracteres que WinAnsi no tiene se vuelven `?`; no hay
recursos externos, enlaces, scripts ni acciones.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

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

_ANCHO, _ALTO = 595, 842  # A4 en puntos
_MARGEN = 50
_LINEAS_POR_PAGINA = 48
_COLUMNAS = 86


def _cadena(texto: str) -> bytes:
    """Una cadena PDF `(...)` con el texto en WinAnsi y los delimitadores escapados."""
    crudo = limpio(texto).encode("cp1252", errors="replace")
    escapado = crudo.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
    return b"(" + escapado + b")"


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


def _partir(texto: str) -> list[str]:
    """Parte una línea larga en varias de hasta `_COLUMNAS` caracteres, sin cortar palabras si se puede."""
    texto = limpio(texto)
    if len(texto) <= _COLUMNAS:
        return [texto]
    salida: list[str] = []
    actual = ""
    for palabra in texto.split(" "):
        while len(palabra) > _COLUMNAS:
            if actual:
                salida.append(actual)
                actual = ""
            salida.append(palabra[:_COLUMNAS])
            palabra = palabra[_COLUMNAS:]
        candidata = f"{actual} {palabra}".strip()
        if len(candidata) > _COLUMNAS:
            salida.append(actual)
            actual = palabra
        else:
            actual = candidata
    if actual:
        salida.append(actual)
    return salida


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
        lineas += _partir(f"  {limpio(r.description)}")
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
    return [parte for linea in lineas for parte in (_partir(linea) if linea else [""])]


def _pagina(lineas: list[str], marca: str | None) -> bytes:
    flujo = bytearray()
    if marca:
        # Marca de agua: texto grande, gris claro y girado 45°, debajo del contenido.
        flujo += b"q 0.88 g BT /F1 62 Tf 0.7071 0.7071 -0.7071 0.7071 110 260 Tm " + _cadena(marca) + b" Tj ET Q\n"
    flujo += b"BT /F1 10 Tf 13 TL " + f"{_MARGEN} {_ALTO - _MARGEN} Td\n".encode()
    for linea in lineas:
        flujo += _cadena(linea) + b" Tj T*\n"
    flujo += b"ET\n"
    return bytes(flujo)


def generar_pdf(doc: Documento) -> bytes:
    """El PDF del documento. Un comprobante interno lleva la leyenda; un simulado, la marca de agua «PRUEBA – SIN VALOR»."""
    marca = MARCA_SIMULADO if doc.document_type == SIMULADO else None
    lineas = lineas_del_documento(doc)
    paginas = [lineas[i : i + _LINEAS_POR_PAGINA] for i in range(0, len(lineas), _LINEAS_POR_PAGINA)] or [[]]

    objetos: list[bytes] = []  # el objeto n está en objetos[n - 1]
    n_paginas = len(paginas)
    # 1 catálogo, 2 árbol de páginas, 3 fuente; luego (página, contenido) por cada página.
    ids_pagina = [4 + 2 * i for i in range(n_paginas)]
    objetos.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = b" ".join(f"{i} 0 R".encode() for i in ids_pagina)
    objetos.append(b"<< /Type /Pages /Kids [" + kids + f"] /Count {n_paginas} >>".encode())
    objetos.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    for i, contenido in enumerate(paginas):
        flujo = _pagina(contenido, marca)
        objetos.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {_ANCHO} {_ALTO}] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {ids_pagina[i] + 1} 0 R >>".encode()
        )
        objetos.append(f"<< /Length {len(flujo)} >>\nstream\n".encode() + flujo + b"endstream")

    salida = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    posiciones: list[int] = []
    for n, cuerpo in enumerate(objetos, start=1):
        posiciones.append(len(salida))
        salida += f"{n} 0 obj\n".encode() + cuerpo + b"\nendobj\n"
    inicio_xref = len(salida)
    salida += f"xref\n0 {len(objetos) + 1}\n0000000000 65535 f \n".encode()
    for pos in posiciones:
        salida += f"{pos:010d} 00000 n \n".encode()
    salida += f"trailer\n<< /Size {len(objetos) + 1} /Root 1 0 R >>\nstartxref\n{inicio_xref}\n%%EOF\n".encode()
    return bytes(salida)
