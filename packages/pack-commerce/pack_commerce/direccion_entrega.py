"""¿Con esta dirección se puede entregar un domicilio? Reglas puras sobre lo que dijo el cliente (sin modelo ni base).

Solo señala lo que falta con certeza: un edificio, conjunto o unidad sin apartamento, una vía sin el número de la casa (si no
se nombra el edificio), o el nombre de un edificio sin calle. Lo que no reconoce (vereda, finca, manzana y lote, señas de un pueblo) pasa: no hay un
formato único, y rechazar una dirección buena deja al cliente sin pedido. Tampoco comprueba que la dirección exista.

Siempre hay salida: si el cliente dice que no hay apartamento o que lo dejen en portería, eso queda en la dirección y basta.
Y si se le preguntó en dos turnos y no lo da, la misma dirección se acepta (`procedimientos._por_pedir`).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

Falta = Literal["via", "numero", "unidad"]

_NUMERO_DICHO = (
    r"(?:un|una|uno|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce|trece|catorce|quince|dieci\w+|veint\w+|treinta|"
    r"cuarenta|cincuenta|sesenta|setenta|ochenta|noventa|cien|ciento|doscientos|trescientos|cuatrocientos|quinientos|"
    r"seiscientos|setecientos|ochocientos|novecientos|mil)"
)
_MARCA = r"(?:\s*(?:#|n°|nº|\bno\b\.?|\bnro\b\.?|\bnum\b\.?|\bnumero\b))?"
_VALOR = rf"(?:\d+\s?-?\s?[a-z]?\b|[a-z]\b|{_NUMERO_DICHO}\b)"

# Diagonal, transversal y circular solo son una vía con su número: «diagonal a la iglesia» es una seña.
_VIA = re.compile(
    r"\b(?:calle|cll?|carrera|cra|kra|kr|cr|avenida|av|avda|autopista|(?:diagonal|diag|dg|transversal|transv|tv|circular)(?=\.?\s*\d))\b"
)
_NOMENCLATURA = re.compile(
    rf"{_VIA.pattern}\.?\s*\d+\s?[a-z]?\b(?:\s*bis\b)?(?:\s*(?:sur|norte|este|oeste)\b)?"
    rf"{_MARCA}\s*\d+\s?[a-z]?\b(?:\s*-?\s*\d+\b)?"
)
_VIA_NUMERADA = re.compile(rf"{_VIA.pattern}\.?\s*\d")
# Con esto se llega sin nomenclatura urbana.
_OTRA_UBICACION = re.compile(
    r"\b(?:vereda|finca|corregimiento|parcelacion|parcela|kilometro|km|manzana|mz|mza|lote|barrio|via|frente|lado|cerca|detras|"
    r"diagonal|esquina|junto|seguido|enseguida|entrada)\b"
)

_SENA = r"(?:frente|lado|cerca|detras|diagonal|junto|contiguo|contigua|enseguida|seguido|pasando|despues|antes|espaldas?|vecino)"
_CONJUNTO = re.compile(
    rf"(?P<sena>\b{_SENA}\s+(?:(?:a|al|de|del|el|la|los|las|con)\s+){{0,3}})?"
    r"\b(?:edifici?o|edif|edf|ed|conjunto|condominio|multifamiliar(?:es)?|torres\s+de|unidad(?!\s*(?:\d|deportiva))|"
    r"(?:torre|bloque|bl)\s*(?:\d+|[a-z])\b)(?!\w)"
)
_UNIDAD = re.compile(
    r"\b(?:apartamento|apartaestudio|apto|aptos|apt|ap|interior|int|casa|oficina|ofic|ofi|of|local|lc|piso|suite|consultorio|"
    rf"habitacion|hab|unidad)\b\.?{_MARCA}\s*{_VALOR}|\b(?:penthouse|ph)\b"
)
# Lo que no es la casa ni la calle: al contar los números de una vía no suma.
_DENTRO = re.compile(
    r"\b(?:apartamento|apartaestudio|apto|aptos|apt|ap|interior|int|oficina|ofic|ofi|of|local|lc|piso|suite|consultorio|habitacion|"
    rf"hab|unidad|torre|bloque|bl|etapa|fase|sector)\b\.?{_MARCA}\s*{_VALOR}"
)
_SIN_UNIDAD = re.compile(
    r"\b(?:porteria|recepcion|lobby|porter[oa]|vigilan(?:te|cia)|abajo)\b|"
    r"\b(?:sin|no\s+(?:tiene|hay|lleva|aplica|es))\b(?:\s+\w+){0,3}?\s+(?:apartamentos?|aptos?|interior|numero|unidad)\b|"
    r"\bno\s+(?:tiene|hay|lleva|aplica)\b|"
    r"\btod[oa]\s+(?:el|la)\s+(?:edificio|casa)\b|\b(?:unic[oa])\b|\b(?:me\s+llaman?|llamar(?:me)?|llamen)\b"
)
_CASA_SOLA = re.compile(r"\bcasa\b")
_SIN_NUMERO = re.compile(r"\b(?:sin|no\s+(?:tiene|hay))\b(?:\s+\w+){0,2}?\s+(?:numero|nomenclatura|placa)\b")
_SUELTO = re.compile(r"(?<![\d#-])\b\d{2,5}[a-z]?\b(?!\s*-\s*\d)")


def plano(texto: str) -> str:
    sin_tildes = "".join(c for c in unicodedata.normalize("NFKD", texto.lower()) if not unicodedata.combining(c))
    return " ".join(sin_tildes.split())


def _dice_la_unidad(texto: str, desde: int) -> bool:
    """El apartamento con su nombre («apto 302») o el número suelto que dio el cliente («edificio Mirador, 302»)."""
    if _UNIDAD.search(texto):
        return True
    con_nomenclatura = _NOMENCLATURA.search(texto) is not None
    resto = _NOMENCLATURA.sub(" ", texto) if con_nomenclatura else texto[desde:]
    return len(_SUELTO.findall(_DENTRO.sub(" ", resto))) == 1


def que_le_falta(direccion: object) -> tuple[Falta, ...]:
    """Lo que hay que preguntarle al cliente para poder entregar; vacío si alcanza (o si no hay dirección que mirar)."""
    texto = plano(str(direccion or ""))
    if not texto:
        return ()
    faltan: list[Falta] = []
    conjunto = next((m for m in _CONJUNTO.finditer(texto) if m["sena"] is None), None)
    hay_via = _VIA.search(texto) is not None
    if hay_via:
        afuera = _DENTRO.sub(" ", texto)
        numeros = len(re.findall(r"\d+", afuera))
        minimo = 2 if _VIA_NUMERADA.search(texto) else 1
        otra = _OTRA_UBICACION.search(texto) or _SIN_NUMERO.search(texto) or re.search(rf"\b{_NUMERO_DICHO}\b", texto)
        if conjunto is None and numeros < minimo and not otra:
            faltan.append("numero")
    elif conjunto is not None and not _OTRA_UBICACION.search(texto):
        # «24 # 65-30, edificio Mirador»: la nomenclatura sin decir «carrera» también ubica.
        if not re.search(r"\d+\s?[a-z]?\s*(?:#|-)\s*\d+", texto):
            faltan.append("via")
    if conjunto is not None and not _SIN_UNIDAD.search(texto) and not _dice_la_unidad(texto, conjunto.end()):
        es_edificio = conjunto[0].lstrip().startswith("ed")
        if not (es_edificio and _CASA_SOLA.search(texto)):
            faltan.append("unidad")
    return tuple(faltan)


_PEDIR: dict[Falta, str] = {
    "via": "la calle o carrera con su número",
    "numero": "el número de la casa o edificio (como # 20-30)",
    "unidad": "el número de apartamento, casa u oficina",
}


def que_pedir(faltan: tuple[Falta, ...]) -> str:
    return " y ".join(_PEDIR[f] for f in faltan)
