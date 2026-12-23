"""Quitar de una imagen lo que no se ve: GPS, cámara, autor y comentarios (Exif, XMP, IPTC y textos).

Para archivos que se publican o que llegan de fuera. No decodifica la imagen: solo recorre sus segmentos, así que no
cambia ni un píxel. Un archivo mal formado levanta `ValueError`: no se entrega algo que no se pudo limpiar.
"""

from __future__ import annotations

import re

_PNG = b"\x89PNG\r\n\x1a\n"
# Listas de lo que se conserva: un bloque desconocido puede traer cualquier dato, así que se quita.
_PNG_DENTRO = frozenset(
    b"IHDR PLTE IDAT IEND tRNS gAMA cHRM sRGB iCCP cICP sBIT bKGD pHYs acTL fcTL fdAT".split()
)
_WEBP_DENTRO = frozenset({b"VP8 ", b"VP8L", b"VP8X", b"ALPH", b"ANIM", b"ANMF", b"ICCP"})
_MAX_BLOQUES = 20_000  # una foto real tiene unos pocos; más es un archivo hecho para gastar CPU
# Dentro de los datos de imagen, `FF 00` es un byte escapado y `FF D0`-`FF D7` son marcas de reinicio.
_SIGUIENTE_MARCADOR = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
_FIN_DE_RELLENO = re.compile(rb"[^\xff]")
_EXIF = b"Exif\x00\x00"


def sin_metadatos(datos: bytes) -> bytes:
    """La imagen sin metadatos. En un JPEG conserva solo la orientación, o las fotos de celular saldrían giradas."""
    if datos[:2] == b"\xff\xd8":
        return quitar_exif_jpeg(datos, conservar_orientacion=True)
    if datos.startswith(_PNG):
        return _limpiar_png(datos)
    if datos[:4] == b"RIFF" and datos[8:12] == b"WEBP":
        return _limpiar_webp(datos)
    return datos


def _orientacion(segmento: bytes) -> int | None:
    """La orientación (2 a 8) de un segmento Exif, o `None` si no trae o es la normal."""
    if not segmento.startswith(_EXIF):
        return None
    tiff = segmento[len(_EXIF) :]
    orden = {b"II": "little", b"MM": "big"}.get(tiff[:2])
    if orden is None:
        return None

    def entero(pos: int, largo: int) -> int:
        return int.from_bytes(tiff[pos : pos + largo], orden)  # type: ignore[arg-type]

    ifd = entero(4, 4)
    for i in range(entero(ifd, 2)):
        campo = ifd + 2 + i * 12
        if campo + 12 > len(tiff):
            return None
        if entero(campo, 2) == 0x0112:
            valor = entero(campo + 8, 2)
            return valor if 2 <= valor <= 8 else None
    return None


def _segmento_de_orientacion(valor: int) -> bytes:
    tiff = b"MM\x00\x2a" + (8).to_bytes(4, "big") + (1).to_bytes(2, "big")
    tiff += b"\x01\x12\x00\x03" + (1).to_bytes(4, "big") + valor.to_bytes(2, "big") + bytes(2) + bytes(4)
    cuerpo = _EXIF + tiff
    return b"\xff\xe1" + (len(cuerpo) + 2).to_bytes(2, "big") + cuerpo


def _se_conserva(marcador: int, inicio: bytes) -> bool:
    """De los segmentos de aplicación solo quedan JFIF, el perfil de color y Adobe: afectan cómo se ve la imagen."""
    if marcador == 0xE2:
        return inicio.startswith(b"ICC_PROFILE\x00")
    return marcador in (0xE0, 0xEE) or not (0xE0 <= marcador <= 0xEF or marcador == 0xFE)


def _contar(bloques: int) -> int:
    if bloques >= _MAX_BLOQUES:
        raise ValueError("demasiados bloques")
    return bloques + 1


def quitar_exif_jpeg(datos: bytes, *, conservar_orientacion: bool = False) -> bytes:
    """El JPEG sin Exif, XMP, IPTC, comentarios ni datos de aplicaciones. Otros formatos pasan igual."""
    if datos[:2] != b"\xff\xd8":
        return datos
    salida = bytearray(datos[:2])
    orientacion: int | None = None
    pos, bloques = 2, 0
    while pos < len(datos):
        bloques = _contar(bloques)
        if datos[pos] != 0xFF or pos + 1 >= len(datos):
            raise ValueError("JPEG mal formado")
        marcador = datos[pos + 1]
        if marcador == 0xFF:  # relleno
            fin_relleno = _FIN_DE_RELLENO.search(datos, pos)
            if fin_relleno is None:
                raise ValueError("JPEG mal formado")
            pos = fin_relleno.start() - 1
            continue
        if marcador == 0xD9:  # fin de la imagen: lo que sigue (otra foto, un mapa de brillo) trae su propio Exif
            return bytes(salida + datos[pos : pos + 2])
        if 0xD0 <= marcador <= 0xD8 or marcador == 0x01:  # sin longitud
            salida += datos[pos : pos + 2]
            pos += 2
            continue
        if pos + 4 > len(datos):
            raise ValueError("JPEG mal formado")
        largo = int.from_bytes(datos[pos + 2 : pos + 4], "big")
        fin = pos + 2 + largo
        if largo < 2 or fin > len(datos):
            raise ValueError("JPEG mal formado")
        if marcador == 0xE1 and conservar_orientacion and orientacion is None:
            orientacion = _orientacion(datos[pos + 4 : fin])
        if marcador == 0xDA:  # datos de imagen: llegan hasta el siguiente marcador
            if orientacion is not None:
                salida += _segmento_de_orientacion(orientacion)
                orientacion, conservar_orientacion = None, False
            siguiente = _SIGUIENTE_MARCADOR.search(datos, fin)
            fin = siguiente.start() if siguiente else len(datos)
        if _se_conserva(marcador, datos[pos + 4 : pos + 16]):
            salida += datos[pos:fin]
        pos = fin
    return bytes(salida)


def _limpiar_png(datos: bytes) -> bytes:
    salida = bytearray(_PNG)
    pos, bloques = len(_PNG), 0
    while pos < len(datos):
        bloques = _contar(bloques)
        fin = pos + 12 + int.from_bytes(datos[pos : pos + 4], "big")
        if fin > len(datos):
            raise ValueError("PNG mal formado")
        tipo = datos[pos + 4 : pos + 8]
        if tipo in _PNG_DENTRO:
            salida += datos[pos:fin]
        if tipo == b"IEND":  # lo que venga después no es parte de la imagen
            return bytes(salida)
        pos = fin
    raise ValueError("PNG mal formado")


def _limpiar_webp(datos: bytes) -> bytes:
    cuerpo = bytearray()
    limite = min(len(datos), 8 + int.from_bytes(datos[4:8], "little"))
    pos, bloques = 12, 0
    while pos + 8 <= limite:
        bloques = _contar(bloques)
        largo = int.from_bytes(datos[pos + 4 : pos + 8], "little")
        fin = pos + 8 + largo
        if fin > len(datos):
            raise ValueError("WebP mal formado")
        tipo = datos[pos : pos + 4]
        if tipo in _WEBP_DENTRO:
            bloque = bytearray(datos[pos:fin])
            if tipo == b"VP8X" and largo:
                bloque[8] &= ~0x0C & 0xFF  # ya no trae Exif (0x08) ni XMP (0x04)
            cuerpo += bloque + (b"\x00" if largo % 2 else b"")
        pos = fin + largo % 2
    if not cuerpo:
        raise ValueError("WebP mal formado")
    return b"RIFF" + (len(cuerpo) + 4).to_bytes(4, "little") + b"WEBP" + bytes(cuerpo)
