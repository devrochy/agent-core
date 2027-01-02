"""Textos del motor: errores de negocio y léxico de confirmación (invariante 3, HU-AOS-05).

Viven en los playbooks del kernel `motor` y `confirmacion` (`core/playbooks/kernel/`), que
viajan con el binario y ningún negocio reemplaza. Fail-closed: un playbook roto lanza (lo cubre
un test de CI), en vez de dejar al motor sin sus mensajes.

La confirmación escrita la decide el clasificador conservador de `clasificador.py` (HU-AOS-09):
"dale", "ok", "listo" o "sí" a secas no confirman una acción ni una etapa. El botón firmado es la
vía preferida. La confirmación de un DATO acepta un asentimiento (`confirmacion_suficiente`,
adenda 2026-10-12 de ADR-0113).
"""

from __future__ import annotations

import re
import unicodedata
from functools import cache
from typing import Any

from core.kernel.tarjeta import RotulosInvalidos

MENSAJES = {
    "fuera_de_etapa": ("accion", "etapa"),
    "confirmacion_requerida": ("accion",),
    "resumen_rechazado": ("accion",),
    "falta_confirmacion": (),
    "sin_confirmacion_pendiente": (),
    "sin_tarea": (),
    "dato_desconocido": ("dato",),
    "dato_del_servidor": ("dato",),
    "tipo_invalido": ("dato", "esperado"),
    "enum_invalido": ("dato",),
    "formato_invalido": ("dato", "esperado"),
    "resolver_rechazo": ("dato", "error"),
    "resolver_no_disponible": ("dato",),
    "procedimiento_no_disponible": (),
    "tarea_en_curso": (),
    "error_interno": (),
    "argumento_ligado": ("dato",),
    "dato_bloqueado": ("dato",),
    "sin_recorrido": ("accion", "procedimientos"),
    # HU-AOS-16: fail-closed por agente y por scope de la conexión.
    "fuera_del_agente": ("accion",),
    # Adenda 2026-10-12 de ADR-0113 (confirmaciones de datos visibles).
    "fuera_de_etapa_falta": ("accion", "etapa", "faltas"),
    "dato_no_dicho": ("dato",),
    "confirmacion_vencida": ("accion",),
    "confirmacion_repedida": (),
    # Adenda 2026-12-28 de ADR-0113: lo que no se guarda al abrir el recorrido.
    "dato_despues_de_iniciar": ("dato",),
    # Adenda 2026-12-28 (b): consultó lo del primer paso sin abrir el recorrido que el cliente ya pidió.
    "recorrido_sin_abrir": ("procedimientos",),
    # Adenda 2026-12-28 (c): guardó un dato que puede traer otro adentro (la ciudad en la dirección).
    "dato_dentro_de_otro": ("guardado", "valor", "rotulo", "dato"),
    # Adenda 2026-12-29: iba a responder sin guardar lo que el cliente acaba de dar.
    "datos_sin_guardar": ("datos",),
    "datos_del_anterior": ("datos",),
    # Adenda 2027-01-01: escribió él el resumen del sistema, sin un recorrido abierto.
    "resumen_sin_recorrido": ("procedimientos",),
    # Smoke de test 2026-10-20: correo con el dominio mal escrito.
    "correo_dudoso": ("dato", "sugerido"),
    # Adenda 2026-11-22 de ADR-0113: la acción confirmada corre con los args que vio el cliente.
    "accion_con_lo_confirmado": ("accion",),
    # Smoke de test 2026-11-30: la misma acción fallando en bucle hasta escalar por `max_iterations`.
    "accion_repetida": ("accion",),
}
_SECCION = re.compile(r"^## ([a-z_]+)$")
_MAX_ERROR_RESOLVER = 300


def _secciones(contenido: str) -> dict[str, list[str]]:
    salida: dict[str, list[str]] = {}
    actual: str | None = None
    for linea in contenido.splitlines():
        m = _SECCION.match(linea)
        if m:
            actual = str(m.group(1))
            salida[actual] = []
        elif actual is not None and linea.strip():
            salida[actual].append(linea.strip())
    return salida


def parsear_mensajes(contenido: str) -> dict[str, str]:
    secciones = _secciones(contenido)
    faltan = sorted(set(MENSAJES) - set(secciones))
    if faltan:
        raise RotulosInvalidos(f"faltan mensajes del motor: {faltan}")
    mensajes: dict[str, str] = {}
    for clave, campos in MENSAJES.items():
        lineas = secciones[clave]
        if len(lineas) != 1:
            raise RotulosInvalidos(f"el mensaje {clave} debe ser una sola línea")
        try:
            lineas[0].format(**{c: "x" for c in campos})
        except (KeyError, IndexError, ValueError) as exc:
            raise RotulosInvalidos(f"el mensaje {clave} usa un campo desconocido: {exc}") from exc
        mensajes[clave] = lineas[0]
    return mensajes


@cache
def mensajes() -> dict[str, str]:
    from core.shared.playbooks import load_core_playbook

    return parsear_mensajes(load_core_playbook("motor"))


def mensaje(clave: str, **campos: str) -> str:
    return mensajes()[clave].format(**campos)


@cache
def _patrones_de_mensajes() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """(clave, patrón) de cada mensaje del motor; `resolver_rechazo` ("{dato}: {error}") va al
    final porque es el más genérico."""
    claves = sorted(mensajes(), key=lambda c: c == "resolver_rechazo")
    salida = []
    for clave in claves:
        partes = re.split(r"\{[a-z_]+\}", mensajes()[clave])
        salida.append((clave, re.compile(".+?".join(re.escape(p) for p in partes), re.DOTALL)))
    return tuple(salida)


def codigo_de_error(texto: Any) -> str:
    """La clave del playbook `motor` de un error ya armado, para la auditoría (solo códigos,
    nunca el texto: puede traer el nombre de un dato o el error de un resolver). `otro` si no es
    un mensaje del motor."""
    if not isinstance(texto, str):
        return "otro"
    try:
        for clave, patron in _patrones_de_mensajes():
            if patron.fullmatch(texto):
                return clave
    except Exception:
        return "otro"
    return "otro"


def error_de_resolver(texto: str) -> str:
    """El error de un resolver lo escribe la habilidad: una línea, acotada."""
    limpio = " ".join(str(texto or "").split())
    return limpio[:_MAX_ERROR_RESOLVER]


# ---------------------------------------------------------------- confirmación


def normalizar(texto: str) -> str:
    """Minúsculas, sin tildes, sin signos ni emojis, espacios simples."""
    sin_tildes = "".join(
        c for c in unicodedata.normalize("NFKD", texto or "") if unicodedata.category(c) != "Mn"
    )
    solo = re.sub(r"[^a-z0-9ñ ]+", " ", sin_tildes.lower())
    return " ".join(solo.split())


def parsear_lexico(contenido: str) -> frozenset[str]:
    frases = frozenset(normalizar(f) for f in _secciones(contenido).get("si", []) if normalizar(f))
    if not frases:
        raise RotulosInvalidos("el léxico de confirmación no tiene frases")
    return frases


@cache
def lexico_si() -> frozenset[str]:
    from core.shared.playbooks import load_core_playbook

    return parsear_lexico(load_core_playbook("confirmacion"))


def secciones(contenido: str) -> dict[str, list[str]]:
    """Secciones `## nombre` de un playbook del kernel (las lee también el clasificador)."""
    return _secciones(contenido)


def confirmacion_alta(texto: str, lexico: frozenset[str] | None = None, eco: str = "") -> bool:
    """¿El texto del cliente es un "sí" explícito con confianza alta?

    Con `lexico`, solo la coincidencia exacta con esas frases. Sin él, el clasificador
    conservador de HU-AOS-09 (`clasificador.es_confirmacion`), que incluye las frases exactas de
    `## si` y nunca acepta un "sí" a secas. `eco` es el mensaje del kernel que el cliente contesta
    (sus palabras acompañan a la marca de confirmación: «confirmo, todo bien con el anual»)."""
    if lexico is not None:
        return normalizar(texto) in lexico
    from core.kernel.procedures.clasificador import es_confirmacion

    return es_confirmacion(texto, eco=eco)


def confirmacion_suficiente(
    texto: str, *, kind: str | None, data_class: str | None = None, eco: str = ""
) -> bool:
    """¿El texto del cliente basta para confirmar lo pendiente? Un único criterio para el kernel al
    empezar el turno y para `confirmar_tarea` (adenda 2026-10-12 de ADR-0113):

    - un DATO personal (`kind = slot`, `dataClass = pii`: correo, dirección, nombre): un
      asentimiento ("sí", "ok", "sí, el correo está bien"; `clasificador.es_asentimiento`): no
      compromete nada y el cliente acaba de verlo;
    - cualquier otra cosa (una acción o una etapa, un dato `public` que puede llevar monto o
      efecto, un dato `payment`): solo la confirmación explícita de HU-AOS-09. Lista permitida, no
      exclusión (revisión de seguridad). `eco` (el mensaje del kernel que contesta) solo ayuda a
      esta vía: el asentimiento de un dato no lo usa.

    Un «sí» a secas que contesta directo el resumen de una acción o una etapa lo resuelve el kernel al
    empezar el turno (`ejecucion._si_al_resumen`, adenda 2026-12-22 de ADR-0113), no esta función."""
    if kind == "slot" and data_class == "pii":
        from core.kernel.procedures.clasificador import es_asentimiento

        return es_asentimiento(texto)
    return confirmacion_alta(texto, eco=eco)
