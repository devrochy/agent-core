"""El horario que eligió el cliente y la pregunta que le hace el servidor (segunda adenda 2026-12-22 de ADR-0050).

`horario_elegido` lee la respuesta del cliente a la lista de horarios: «el primer horario», «1», «miércoles a las 11», o el
título de la fila que tocó. Es estricta: si el mensaje dice algo más, si encaja con varios horarios o si no se sabe a cuál
lista contesta, devuelve None y el agente sigue la conversación. Elegir no agenda nada: solo abre la pregunta."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from core.mcp.types import PreguntaDelSistema, ToolContext
from pack_inmobiliario import visitas
from pack_inmobiliario.config import config_del_negocio
from pack_inmobiliario.pregunta_visita import _FECHA, _HORA, _MESES, _plano

_MAX_LARGO = 100
_ORDINALES = {
    "primer": 1, "primero": 1, "primera": 1, "segundo": 2, "segunda": 2, "tercer": 3, "tercero": 3, "tercera": 3,
    "cuarto": 4, "cuarta": 4, "quinto": 5, "quinta": 5, "sexto": 6, "sexta": 6, "septimo": 7, "septima": 7,
    "octavo": 8, "octava": 8, "noveno": 9, "novena": 9, "decimo": 10, "decima": 10,
}  # fmt: skip
_DIAS = {_plano(d): n for n, d in enumerate(visitas._DIAS)} | {_plano(d)[:3]: n for n, d in enumerate(visitas._DIAS)}
_DIA_DEL_MES = re.compile(rf"\b(?:{'|'.join(sorted(_DIAS, key=len, reverse=True))})\s+(\d{{1,2}})\b(?!\s*:)")
_FRANJA = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s+de\s+la\s+(manana|tarde|noche)\b")
_HORA_SIN_FRANJA = re.compile(r"\blas?\s+(\d{1,2})(?::(\d{2}))?\b|\b(\d{1,2}):(\d{2})\b")
_CORTESIA = frozenset({
    "el", "la", "las", "los", "lo", "de", "del", "a", "en", "para", "por", "favor", "porfa", "porfavor", "horario", "hora",
    "opcion", "numero", "dia", "si", "perfecto", "listo", "dale", "ok", "vale", "bueno", "quiero", "quisiera", "prefiero",
    "mejor", "me", "sirve", "queda", "bien", "gracias", "ese", "esa", "tomo", "elijo", "escojo", "agendame",
})  # fmt: skip


def horario_elegido(respuesta: str, ofrecido: str, horarios: Sequence[datetime]) -> int | None:
    """El número (1..n) del único horario que el cliente eligió con claridad, o None. Puro; horas en la zona del negocio."""
    texto = _plano(respuesta)
    if not texto or len(texto) > _MAX_LARGO or "?" in texto:
        return None
    posibles = set(range(1, len(horarios) + 1))
    con_hora = con_dia = False

    def quedan(condicion: Any) -> None:
        nonlocal posibles
        posibles = {n for n in posibles if condicion(horarios[n - 1])}

    for m in _FECHA.finditer(texto):
        quedan(lambda h, m=m: (h.day, h.month) == (int(m[1]), _MESES[m[2]]))
        con_dia = True
    texto = _FECHA.sub(" ", texto)
    for m in _HORA.finditer(texto):
        hora = int(m[1]) % 12 + (12 if m[3] == "p" else 0)
        quedan(lambda h, m=m, hora=hora: (h.hour, h.minute) == (hora, int(m[2] or 0)))
        con_hora = True
    texto = _HORA.sub(" ", texto)
    for m in _FRANJA.finditer(texto):
        hora = int(m[1]) % 12 + (0 if m[3] == "manana" else 12)
        quedan(lambda h, m=m, hora=hora: (h.hour, h.minute) == (hora, int(m[2] or 0)))
        con_hora = True
    texto = _FRANJA.sub(" ", texto)
    for m in _HORA_SIN_FRANJA.finditer(texto):
        hora, minuto = int(m[1] or m[3]), int(m[2] or m[4] or 0)
        # «a las 11» puede ser de la mañana o de la noche: si se ofrecieron las dos, quedan dos y no se elige.
        quedan(lambda h, hora=hora, minuto=minuto: h.minute == minuto and h.hour in {hora, hora % 12, hora % 12 + 12})
        con_hora = True
    texto = _HORA_SIN_FRANJA.sub(" ", texto)
    for m in _DIA_DEL_MES.finditer(texto):
        quedan(lambda h, m=m: h.day == int(m[1]))
        con_dia = True
    texto = _DIA_DEL_MES.sub(lambda m: m[0].rsplit(" ", 1)[0], texto)

    numeros: set[int] = set()
    palabras = re.findall(r"\w+", texto)
    # «opción 2», «el primer horario» y «2» a secas cuentan en la lista; «el 2» y «el primero» pueden ser una fecha.
    es_posicion = len(palabras) == 1 or bool({"horario", "opcion", "numero"} & set(palabras))
    for palabra in palabras:
        if palabra in _DIAS:
            quedan(lambda h, palabra=palabra: h.weekday() == _DIAS[palabra])
            con_dia = True
        elif palabra in _ORDINALES or palabra.isdecimal():
            numeros.add(_ORDINALES.get(palabra) or int(palabra))
            es_posicion = es_posicion or (palabra in _ORDINALES and not palabra.startswith("primer"))
        elif palabra not in _CORTESIA:
            return None
    if len(numeros) > 1:
        return None
    if numeros:
        numero = next(iter(numeros))
        # «el segundo del jueves» o «el 5» cuando también se ofreció el día 5: no se sabe qué cuenta.
        if con_dia or (not es_posicion and not con_hora and numero in {h.day for h in horarios}):
            return None
        posibles &= {numero}
    elif not con_hora and not con_dia:
        return None
    if len(posibles) != 1:
        return None
    elegido = next(iter(posibles))
    return elegido if _lo_acaba_de_leer(ofrecido, horarios[elegido - 1], elegido if numeros else None) else None


def _lo_acaba_de_leer(ofrecido: str, horario: datetime, numero: int | None) -> bool:
    """¿El último mensaje mostraba ese horario? Y, si eligió por posición, ¿todo lo que lleva ese número es ese horario?"""

    def lo_dice(texto: str) -> bool:
        plano = _plano(texto)
        fechas = {(int(d), _MESES[m]) for d, m in _FECHA.findall(plano)}
        horas = {(int(h) % 12 + (12 if s == "p" else 0), int(m or 0)) for h, m, s in _HORA.findall(plano)}
        return (horario.day, horario.month) in fechas and (horario.hour, horario.minute) in horas

    if not lo_dice(ofrecido):
        return False
    if numero is None:
        return True
    # Sin numerar (la prueba del panel lo escribe el modelo) no se sabe si el orden es el mismo.
    lineas = [x for x in ofrecido.splitlines() if re.match(rf"\W*{numero}\s*[.)\-:]\W", x + " ")]
    return bool(lineas) and all(lo_dice(x) for x in lineas)


def _elegir(accion: str) -> Any:
    async def elegir(context: ToolContext, respuesta: str, ofrecido: str) -> dict[str, Any] | None:
        oferta = await visitas.ultima_oferta(context)
        if oferta is None or oferta.accion != accion:
            return None
        zona = await visitas.zona_del_negocio()
        numero = horario_elegido(respuesta, ofrecido, [h.astimezone(zona) for h in oferta.horarios])
        return {**oferta.argumentos, "horario": numero} if numero is not None else None

    return elegir


async def _por_agendar(arguments: dict[str, Any], context: ToolContext) -> str | None:
    inmueble, _ = await visitas._inmueble_mostrado(arguments, context)
    if inmueble is None:
        return None
    zona = await visitas.zona_del_negocio()
    if context.sandbox is not None:
        horarios = await visitas.ofrecidos_en_prueba(context)
    else:
        horarios = await visitas.ofrecidos(context.conversation_id, inmueble.id)
        if await visitas._visita_del_cliente_al_inmueble(context.customer_id, inmueble.id, zona) is not None:
            return None  # la acción lo va a rechazar: no se pregunta por algo que no se puede hacer
    inicio = visitas.elegir_horario(horarios, arguments.get("horario"))
    if inicio is None:
        return None
    config = await config_del_negocio()
    return visitas._confirmacion(zona, config.texto_preguntar_visita, visitas._titulo(inmueble), inicio)


async def _por_reprogramar(arguments: dict[str, Any], context: ToolContext) -> str | None:
    if context.sandbox is not None:
        return None  # la prueba del panel no crea visitas
    config = await config_del_negocio()
    visita, _ = await visitas._resolver_visita(arguments.get("visita"), context, config)
    if visita is None:
        return None
    inicio = visitas.elegir_horario(await visitas.ofrecidos(context.conversation_id, visita.id), arguments.get("horario"))
    if inicio is None:
        return None
    zona = await visitas.zona_del_negocio()
    return visitas._confirmacion(zona, config.texto_preguntar_cambio_visita, visita.titulo, inicio)


AGENDAR = PreguntaDelSistema(elegir=_elegir("agendar"), redactar=_por_agendar)
REPROGRAMAR = PreguntaDelSistema(elegir=_elegir("reprogramar"), redactar=_por_reprogramar)
