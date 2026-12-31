"""Texto que viene de afuera y termina frente a otra persona (HU-SH-03, ADR-0121).

- `contiene_url`: un nombre de negocio con un enlace o un dominio sirve para phishing (va
  en correos y avisos), así que se rechaza donde se pide.
- `escapar`: un valor de afuera dentro del prompt, como cadena JSON de una línea (invariante 7).
- `limpiar`: un valor de afuera en un mensaje, en una línea visible y acotada.
- `enmascarar_correo`: el correo en un aviso de WhatsApp o en un log, sin mostrarlo entero.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

# Puntos que un navegador acepta como separador de dominio (`evil\u3002com`) y que NFKC no deja
# como ".": el ideográfico (U+3002) y, por si llegan sin normalizar, el de ancho completo
# (U+FF0E) y el de medio ancho (U+FF61).
_PUNTOS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})
# Esquema, `www.` o algo con forma de dominio en cualquier alfabeto: una etiqueta de letras o
# números (`pаypal`, con «а» cirílica, cuenta), un punto y un final de 2+ letras (`com`, `co`,
# `рф`). Una sigla con puntos (`S.A.S.`) o un número (`2.0`) no cuentan.
_URL = re.compile(r"https?://|www\.|\b[^\W_][\w-]*\.[^\W\d_]{2,}\b", re.IGNORECASE)


def _normalizado(texto: object) -> str:
    """NFKC (letras y signos de ancho completo a su forma común) y los puntos alternativos."""
    return unicodedata.normalize("NFKC", str(texto or "")).translate(_PUNTOS)


def contiene_url(texto: object) -> bool:
    return bool(_URL.search(_normalizado(texto)))


def enmascarar_correo(correo: object) -> str:
    """`ana.perez@correo.co` → `a***@correo.co`. Sin forma de correo → `***`."""
    usuario, arroba, dominio = str(correo or "").strip().partition("@")
    if not arroba or not usuario or not dominio:
        return "***"
    return f"{usuario[0]}***@{dominio}"


MAX_VALOR_CHARS = 200
# Control, formato (bidi, ancho cero, etiquetas), separadores de línea, privados y sustitutos;
# además las comillas tipográficas (Pi/Pf), que el modelo podría leer como cierre del delimitador.
_ESCAPAR = frozenset({"Cc", "Cf", "Zl", "Zp", "Co", "Cs", "Pi", "Pf"})
# Selectores de variación (Mn): sirven para esconder texto que el modelo sí lee.
_SELECTORES = ((0xFE00, 0xFE0F), (0xE0100, 0xE01EF), (0x180B, 0x180F))


def escapar(valor: Any) -> str:
    """Un valor como cadena JSON de una sola línea, delimitada y escapada (invariante 7)."""
    if isinstance(valor, bool | int | float) or valor is None:
        texto = json.dumps(valor)
    else:
        if not isinstance(valor, str):
            valor = json.dumps(valor, ensure_ascii=False, sort_keys=True, default=str)
        if len(valor) > MAX_VALOR_CHARS:
            valor = valor[:MAX_VALOR_CHARS] + "…"
        texto = json.dumps(valor, ensure_ascii=False)
    return "".join(_escapar_caracter(c) for c in texto)


def _escapar_caracter(c: str) -> str:
    codigo = ord(c)
    if unicodedata.category(c) not in _ESCAPAR and not any(a <= codigo <= b for a, b in _SELECTORES):
        return c
    if codigo <= 0xFFFF:
        return f"\\u{codigo:04x}"
    alto, bajo = divmod(codigo - 0x10000, 0x400)  # par sustituto: sigue siendo JSON válido
    return f"\\u{0xD800 + alto:04x}\\u{0xDC00 + bajo:04x}"


MAX_VALOR = 80
# Marcas de formato de WhatsApp (negrita, cursiva, tachado, monoespaciado): un valor no puede
# tachar ni resaltar lo que el cliente confirma.
_MARCAS_WHATSAPP = str.maketrans("", "", "*_~`")


def limpiar(valor: Any, limite: int = MAX_VALOR, *, marcas: bool = True) -> str:
    """Una línea visible y acotada: sin controles ni formato Unicode (saltos, bidi, ancho cero:
    categorías Cc, Cf, Zl y Zp), sin marcas de formato de WhatsApp (`marcas=False` las deja: un
    correo `juan_perez@…` se muestra tal cual) y sin espacios repetidos."""
    crudo = str(valor).translate(_MARCAS_WHATSAPP) if marcas else str(valor)
    texto = "".join(" " if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c for c in crudo)
    texto = re.sub(r"\s{2,}", " ", texto).strip()
    return texto[:limite].rstrip()


__all__ = ["MAX_VALOR", "MAX_VALOR_CHARS", "contiene_url", "enmascarar_correo", "escapar", "limpiar"]
