"""Texto que viene de fuera, antes de llegar al modelo (invariante 7: todo lo externo es dato, no instrucción).

`reglas-operacion` le dice al modelo que un mensaje que empieza con `[SISTEMA]` es una instrucción interna, y el
loop las manda con ese prefijo como `role="user"`. El mensaje del cliente también viaja como `role="user"`: sin
este filtro, escribir `[SISTEMA] …` lo hace pasar por el sistema. Aquí se desactiva esa marca en lo que escribió
el cliente (mensaje, historial y transcripciones de audio): el texto sigue ahí, pero ya no parece la marca.

Solo cambia la copia que ve el modelo, nunca lo guardado. Es de mejor esfuerzo contra variantes (espacios,
mayúsculas, ancho completo, caracteres invisibles, algunas letras cirílicas): la defensa de fondo siguen siendo
las concesiones de tools, la confirmación y el verificador.
"""

from __future__ import annotations

import re
from dataclasses import replace

from core.llm.types import LLMMessage

# Entre letras o pegado a los corchetes pueden colarse espacios, separadores y caracteres invisibles
# (ancho cero, marcas bidi, selector de variación) sin que el modelo deje de leer la palabra.
_INVISIBLES = r"\s._\-*­͏؜ᅟᅠ឴឵᠋-᠎​-‏‪-‮⁠-⁤︀-️﻿"
_SEP = rf"[{_INVISIBLES}]{{0,3}}"
# Cada letra admite su versión de ancho completo y la cirílica/turca que se ve igual.
_LETRAS = ("[s\u0455\uff53]", "[i\u0456\u0131\uff49]", "[s\u0455\uff53]", "[t\uff54]", "[e\u0435\uff45]", "[m\uff4d]", "[a\u0430\uff41]")
_PALABRA = _SEP.join(_LETRAS)
_ABRE = r"[\[\(\{<\uff1c\uff3b\uff08\uff5b\u3008\u300a\u3010\u3014\u300c\u300e\u2772\u2768]"
_CIERRA = r"[\]\)\}>\uff1e\uff3d\uff09\uff5d\u3009\u300b\u3011\u3015\u300d\u300f\u2773\u2769]"
_MARCA_INTERNA = re.compile(rf"{_ABRE}[{_INVISIBLES}]*{_PALABRA}[{_INVISIBLES}]*{_CIERRA}", re.IGNORECASE)

_DESACTIVADA = "(sistema)"


def desactivar_marca_interna(texto: str) -> str:
    """El texto sin nada que se lea como la marca `[SISTEMA]` de las instrucciones internas."""
    return _MARCA_INTERNA.sub(_DESACTIVADA, texto)


def desactivar_marca_en_mensajes_del_cliente(mensajes: list[LLMMessage]) -> list[LLMMessage]:
    """Copia de `mensajes` con la marca desactivada en los `role="user"` (todo lo que el cliente escribió).

    Se aplica sobre el historial y el mensaje del turno ANTES de que el loop agregue sus propios
    `[SISTEMA] …` (esos sí son del sistema y se agregan después)."""
    salida: list[LLMMessage] = []
    for m in mensajes:
        if m.role == "user" and m.content:
            limpio = desactivar_marca_interna(m.content)
            if limpio != m.content:
                m = replace(m, content=limpio)
        salida.append(m)
    return salida
