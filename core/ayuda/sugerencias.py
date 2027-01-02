"""Preguntas de ejemplo para abrir la ayuda, según la sección del panel y el nivel (HU-AYU-04).

Son ejemplos de qué se puede preguntar, no contenido de la wiki. Una sección sin ejemplos propios, como las de un pack
que el core no nombra, usa las generales.
"""

from __future__ import annotations

from core.ayuda.nivel import Nivel, alcanza

MAX_SUGERENCIAS = 4

_GENERALES: tuple[tuple[Nivel, str], ...] = (
    ("administrador", "¿Por dónde empiezo?"),
    ("administrador", "¿Cómo conecto WhatsApp?"),
    ("usuario", "¿Cómo respondo yo mismo una conversación?"),
    ("usuario", "¿Cómo busco a un cliente?"),
    ("usuario", "¿Cómo reporto un problema?"),
)
_POR_SECCION: dict[str, tuple[tuple[Nivel, str], ...]] = {
    "conversations": (
        ("usuario", "¿Cómo respondo yo mismo una conversación?"),
        ("usuario", "¿Cómo le devuelvo la conversación al agente?"),
        ("usuario", "¿Por qué el agente no respondió?"),
    ),
    "leads": (
        ("usuario", "¿Cómo busco a un cliente?"),
        ("usuario", "¿Cómo corrijo los datos de un cliente?"),
        ("usuario", "¿Cómo descargo la lista de clientes?"),
    ),
    "connections": (
        ("administrador", "¿Cómo conecto WhatsApp?"),
        ("administrador", "¿Cómo pauso una conexión?"),
        ("administrador", "¿Cómo pongo el chat en mi página web?"),
    ),
    "agents": (
        ("administrador", "¿Cómo creo un agente?"),
        ("administrador", "¿Cómo cambio la forma de hablar del agente?"),
        ("administrador", "¿Por qué no veo mis cambios en el chat?"),
    ),
    "plan": (
        ("administrador", "¿Qué pasa si se acaban los créditos?"),
        ("administrador", "¿Cómo compro más créditos?"),
        ("administrador", "¿Cómo cambio de plan?"),
    ),
    "settings": (
        ("administrador", "¿Cómo cambio el horario de atención?"),
        ("administrador", "¿Cómo cambio los datos del negocio?"),
    ),
    "collaborators": (
        ("administrador", "¿Cómo invito a una persona a mi equipo?"),
        ("administrador", "¿Cómo limito lo que ve un colaborador?"),
    ),
    "automatizaciones": (
        ("administrador", "¿Cómo apago una automatización?"),
        ("administrador", "¿Cómo cambio la hora de un mensaje automático?"),
    ),
}


def sugerencias(seccion: str | None, nivel: Nivel) -> list[str]:
    """Hasta cuatro, sin las de un nivel superior; primero las de la sección."""
    candidatas = (*_POR_SECCION.get(seccion or "", ()), *_GENERALES)
    return list(dict.fromkeys(texto for requerido, texto in candidatas if alcanza(nivel, requerido)))[:MAX_SUGERENCIAS]
