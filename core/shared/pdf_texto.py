"""PDF mínimo de solo texto, sin dependencias: lo usan los packs que entregan un documento descargable.

Un PDF válido (fuente base Helvetica, codificación WinAnsi) escrito a mano: así la imagen no exige librerías ni
paquetes del sistema y el resultado es determinista. El texto es dato no confiable: cada cadena sale escapada como
cadena PDF (`\\`, `(`, `)`) y los caracteres que WinAnsi no tiene se vuelven `?`; no hay recursos externos, enlaces,
scripts ni acciones.
"""

from __future__ import annotations

import unicodedata

_ANCHO, _ALTO = 595, 842  # A4 en puntos
_MARGEN = 50
_LINEAS_POR_PAGINA = 48
_COLUMNAS = 86


def limpio(texto: str | None) -> str:
    """NFKC y sin caracteres de control, de formato ni separadores de línea: lo que llega a un PDF o a un XML."""
    if not texto:
        return ""
    normal = unicodedata.normalize("NFKC", texto)
    # Cs (sustitutos sueltos) y Cn (no asignados, como U+FFFE/U+FFFF) no son legales en XML 1.0 y rompen la emisión.
    return "".join(c for c in normal if unicodedata.category(c) not in {"Cc", "Cf", "Cs", "Cn", "Zl", "Zp"}).strip()


def _cadena(texto: str) -> bytes:
    """Una cadena PDF `(...)` con el texto en WinAnsi y los delimitadores escapados."""
    crudo = limpio(texto).encode("cp1252", errors="replace")
    escapado = crudo.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
    return b"(" + escapado + b")"


def partir(texto: str) -> list[str]:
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


def pdf_de_lineas(lineas: list[str], *, marca: str | None = None) -> bytes:
    """El PDF con una línea de texto por elemento (pártelas antes con `partir`); `marca` es la marca de agua."""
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
