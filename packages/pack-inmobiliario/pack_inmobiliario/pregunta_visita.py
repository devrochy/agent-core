"""¿El agente ya le preguntó al cliente por ESTA visita? (adenda 2026-12-22 de ADR-0050).

El modelo a veces pregunta «¿confirmas la visita…?» antes de llamar la acción. El kernel comprueba que el cliente contestó
«sí» a ese mensaje; aquí el pack comprueba que el mensaje decía lo mismo que se va a ejecutar: la acción, el inmueble, el día y
la hora, leídos del estado del servidor (horarios ofrecidos, visitas del cliente), nunca de lo que diga el modelo ahora.

Solo agendar y mover: cancelar es irreversible y siempre se confirma con la pregunta del sistema. Conservador: ante cualquier duda responde `False` y el cliente confirma con la pregunta del sistema, como siempre."""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from core.mcp.types import ToolContext
from pack_inmobiliario import desplazamiento, visitas
from pack_inmobiliario.config import config_del_negocio

Accion = Literal["agendar", "reprogramar"]

_MESES = {m: n for n, m in enumerate(visitas._MESES, start=1)} | {m[:3]: n for n, m in enumerate(visitas._MESES, start=1)}
_FECHA = re.compile(rf"\b(\d{{1,2}})\s+(?:de\s+)?({'|'.join(sorted(_MESES, key=len, reverse=True))})\b")
_HORA = re.compile(r"(?:\ba\s+las?\s+)?\b(\d{1,2})(?::(\d{2}))?\s*([ap])\s?\.?\s?m\b")
# Una hora que no se puede leer entera («a las 7», «19:00», «7 de la noche») deja la pregunta sin reconocer.
_HORA_SUELTA = re.compile(r"\b\d{1,2}:\d{2}\b|\ba\s+las\s+\w+|\ba\s+la\s+una\b|\b\d{1,2}\s+de\s+la\s+(?:manana|tarde|noche)\b")
_DIA = re.compile(r"\b(lunes|martes|miercoles|jueves|viernes|sabado|domingo)\b")
_NUMERO_INMUEBLE = re.compile(
    r"\b(?:apartamento|apto|apartaestudio|casa|local|oficina|bodega|lote|finca|inmueble|propiedad)\s+"
    r"(?:numero\s+|#\s*)?(\d{1,2})\b"
)
_CANCELAR = re.compile(r"\bcancel\w*")
_MOVER = re.compile(r"\b(?:reprogram|reagend|cambi|mover|muev|pasar|paso)\w*")
# La pregunta entera, sin el inmueble ni la fecha, tiene que ser una de estas formas: «¿confirmas la visita…?», «¿la agendo
# así?», «¿confirmas el cambio?». Buscar solo «agend…» aceptaría «¿quieres ver fotos antes de agendar?».
_CONFIRMAS = frozenset({"confirmas", "confirma", "confirmamos"})
_VERBOS = {
    "agendar": frozenset({"agendo", "agendamos", "reservo", "reservamos", "programo", "programamos"}),
    "reprogramar": frozenset({"cambio", "cambiamos", "muevo", "movemos", "paso", "pasamos", "reprogramo", "reprogramamos"}),
}
_ANTES = frozenset({"me", "nos", "te", "la", "lo", "se", "entonces"})
_DESPUES = frozenset({
    "la", "el", "lo", "tu", "su", "te", "visita", "cita", "a", "al", "para", "de", "del", "en", "ese", "esa", "dia", "hora", "y",
    "misma", "mismo", "asi", "por", "favor",
})  # fmt: skip
_DEL_CAMBIO = frozenset({"cambio", "nueva", "nuevo", "horario", "fecha"})


@dataclass(frozen=True)
class Inmuebles:
    """Lo que hace falta para saber de cuál inmueble habla el mensaje."""

    titulo: str
    numero: int | None  # su número en la lista que ve el cliente
    otros: Sequence[str]  # títulos de los demás que podría estar nombrando
    por_la_fecha: bool = False  # la visita que se mueve ya quedó identificada por su fecha de hoy


def _plano(texto: str) -> str:
    sin_tildes = "".join(c for c in unicodedata.normalize("NFKD", texto or "") if not unicodedata.combining(c))
    return re.sub(r"[\s*_]+", " ", sin_tildes.lower()).strip()


def _pregunta_final(texto: str) -> str | None:
    """La única pregunta del mensaje, si es lo último que dice."""
    if texto.count("¿") != 1 or texto.count("?") != 1:
        return None
    antes, _, resto = texto.partition("¿")
    pregunta, cierre, despues = resto.partition("?")
    if not cierre or "?" in antes or any(c.isalnum() for c in despues):
        return None
    return pregunta.strip()


def _pregunta_por_la_accion(texto: str, accion: Accion, titulo: str) -> bool:
    pregunta = _pregunta_final(texto)
    if pregunta is None or _CANCELAR.search(texto) or bool(_MOVER.search(texto)) != (accion == "reprogramar"):
        return False
    for patron in (_titulo_suelto(titulo), _NUMERO_INMUEBLE, _FECHA, _HORA, _DIA):
        pregunta = patron.sub(" ", pregunta) if patron is not None else pregunta
    palabras = re.findall(r"\w+", pregunta)
    while palabras and palabras[0] in _ANTES:
        palabras.pop(0)
    if not palabras or palabras[0] not in _CONFIRMAS | _VERBOS[accion]:
        return False
    return set(palabras[1:]) <= (_DESPUES | _DEL_CAMBIO if accion == "reprogramar" else _DESPUES)


def _momentos_coinciden(texto: str, debe: Collection[datetime], puede: Collection[datetime]) -> bool:
    """El mensaje nombra el día y la hora de cada `debe`, y ninguno que no sea de `debe` o `puede`."""
    fechas = {(int(d), _MESES[m]) for d, m in _FECHA.findall(texto)}
    horas = {(int(h) % 12 + (12 if s == "p" else 0), int(m or 0)) for h, m, s in _HORA.findall(texto)}
    if _HORA_SUELTA.search(_HORA.sub(" ", texto)):
        return False
    todos = [*debe, *puede]
    if set(_DIA.findall(texto)) - {_plano(visitas._DIAS[x.weekday()]) for x in todos}:
        return False
    if fechas - {(x.day, x.month) for x in todos} or horas - {(x.hour, x.minute) for x in todos}:
        return False
    return all((x.day, x.month) in fechas and (x.hour, x.minute) in horas for x in debe)


def _titulo_suelto(titulo: str) -> re.Pattern[str] | None:
    return re.compile(rf"(?<!\w){re.escape(titulo)}(?!\w)") if titulo else None


def _es_el_inmueble(texto: str, inmuebles: Inmuebles) -> bool:
    propio = _plano(inmuebles.titulo)
    otros = [_plano(o) for o in inmuebles.otros]
    # Del más largo al más corto: «Apartamento en Palermo» no se lee dentro de «Apartamento en Palermo Grande».
    resto, nombrados = texto, set()
    for titulo in sorted({propio, *otros}, key=len, reverse=True):
        patron = _titulo_suelto(titulo)
        if patron is not None and patron.search(resto):
            nombrados.add(titulo)
            resto = patron.sub(" | ", resto)
    if nombrados - {propio}:
        return False
    # Sobre el texto entero: un título «Apartamento 1» también puede ser el número 1 de la lista.
    numeros = {int(n) for n in _NUMERO_INMUEBLE.findall(texto)}
    if numeros and numeros != {inmuebles.numero}:
        return False
    # Siempre tiene que decir cuál: aunque se haya mostrado uno solo, el mensaje podría hablar de otro.
    return bool(numeros) or (bool(nombrados) and propio not in otros) or inmuebles.por_la_fecha


def reconoce(
    texto: str,
    accion: Accion,
    inmuebles: Inmuebles,
    *,
    debe: Collection[datetime] = (),
    puede: Collection[datetime] = (),
) -> bool:
    """¿`texto` le preguntó al cliente si confirma exactamente esta acción? Puro."""
    plano = _plano(texto)
    return (
        _pregunta_por_la_accion(plano, accion, _plano(inmuebles.titulo))
        and _momentos_coinciden(plano, debe, puede)
        and _es_el_inmueble(plano, inmuebles)
    )


# ------------------------------------------------------------------------------------------------ por acción
async def _titulos(ids: Sequence[uuid.UUID]) -> list[str]:
    encontrados = [await visitas._inmueble(i) for i in ids]
    return [visitas._titulo(i) for i in encontrados if i is not None]


async def por_agendar(arguments: dict[str, Any], context: ToolContext, texto: str) -> bool:
    inmueble, _ = await visitas._inmueble_mostrado(arguments, context)
    if inmueble is None:
        return False
    if context.sandbox is not None:
        horarios = await visitas.ofrecidos_en_prueba(context)
    else:
        horarios = await visitas.ofrecidos(context.conversation_id, inmueble.id)
    inicio = visitas.elegir_horario(horarios, arguments.get("horario"))
    if inicio is None:
        return False
    inicio = inicio.astimezone(await visitas.zona_del_negocio())
    lista = await desplazamiento.mostrados(context.conversation_id)
    numero = lista.index(inmueble.id) + 1 if inmueble.id in lista else None
    otros = await _titulos([i for i in lista if i != inmueble.id])
    return reconoce(texto, "agendar", Inmuebles(visitas._titulo(inmueble), numero, otros), debe=[inicio])


async def _visita(arguments: dict[str, Any], context: ToolContext) -> tuple[Any, list[Any]]:
    if context.sandbox is not None:
        return None, []  # la prueba del panel no crea visitas: no hay con qué comparar
    visita, _ = await visitas._resolver_visita(arguments.get("visita"), context, await config_del_negocio())
    if visita is None:
        return None, []
    propias = await visitas.visitas_activas_del_cliente(context.customer_id, await visitas.zona_del_negocio())
    return visita, [v for v in propias if v.id != visita.id]


async def por_reprogramar(arguments: dict[str, Any], context: ToolContext, texto: str) -> bool:
    visita, otras = await _visita(arguments, context)
    if visita is None:
        return False
    nuevo = visitas.elegir_horario(await visitas.ofrecidos(context.conversation_id, visita.id), arguments.get("horario"))
    if nuevo is None:
        return False
    nuevo = nuevo.astimezone(await visitas.zona_del_negocio())
    # El mensaje dice cuál mueve por su fecha de hoy o, si es la única, por el inmueble; y siempre a cuándo.
    titulos = [v.titulo for v in otras]
    if reconoce(texto, "reprogramar", Inmuebles(visita.titulo, None, titulos, por_la_fecha=True), debe=[visita.inicio, nuevo]):
        return True
    unica = Inmuebles(visita.titulo, None, titulos)
    return not otras and reconoce(texto, "reprogramar", unica, debe=[nuevo], puede=[visita.inicio])
