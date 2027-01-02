"""La confirmación se dice una sola vez (hallazgos F23 y F43).

Al terminar una acción, la tool deja su confirmación exacta (`_safe_append`: «¡Listo! Tu visita a … quedó para el …») y el
modelo suele escribir la suya encima («Listo, tu visita quedó agendada»). `unir` cambia la frase del modelo que repite esa
confirmación por la del sistema.

Solo se quita una frase que afirma el mismo cierre y no agrega nada: cada palabra, fecha y hora está en la oración de cierre
del sistema o en el vocabulario cerrado de abajo. Con un dato de más («llega mañana»), una pregunta o un enlace, se queda.
Las confirmaciones nunca se alteran. Puro, sin red ni base: qué cosas puede cerrar una acción («visita», «pedido») lo declara
cada pack (`BaseModule.objetos_de_cierre`) y llega en `objetos`.

Del resumen que el modelo escribe junto a la confirmación también se quitan el número del pedido y el total que ella ya
trae («Total: $65.000», «…, por $65.000, …»); lo que la confirmación no dice (producto, entrega, pago) se queda.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from itertools import pairwise

# Verbo del cierre → qué clase de cierre es. Raíces sobre el texto sin tildes.
_CLASES: dict[str, re.Pattern[str]] = {
    "agendar": re.compile(r"\b(?:agend(?:e|ad[oa]s?)|reserv(?:e|ad[oa]s?)|programad[oa]s?|quedo para)\b"),
    "mover": re.compile(r"\b(?:movi(?:d[oa]s?)?|reagend(?:e|ad[oa]s?)|reprogram(?:e|ad[oa]s?)|cambi(?:e|ad[oa]s?))\b"),
    "cancelar": re.compile(r"\b(?:cancel(?:e|ad[oa]s?)|anul(?:e|ad[oa]s?))\b"),
    "confirmar": re.compile(r"\b(?:confirm(?:e|ad[oa]s?)|registr(?:e|ad[oa]s?)|cread[oa]s?)\b"),
}
_NEGACION = re.compile(r"\b(?:no|sin|aun|todavia|falta|cuando|para que|pendiente)\b")
_CONDICION = re.compile(r"\bsi\b", re.IGNORECASE)  # sobre el texto con tildes: «sí» afirma, «si» condiciona
# «Sí» y «claro» no están aquí: solos en una frase pueden responder otra pregunta del cliente.
_INTERJECCIONES = frozenset({"listo", "lista", "perfecto", "excelente", "genial", "hecho", "super", "ya", "buenisimo"})
_RELLENO = _INTERJECCIONES | frozenset({
    "si", "claro", "tu", "tus", "su", "la", "el", "lo", "te", "de", "del", "al", "a", "para", "en", "y", "por", "las", "los",
    "con", "ha", "he", "quedo", "queda", "quedado", "esta", "fue", "sido", "correctamente", "exito", "exitosamente",
})  # fmt: skip
# Fin de frase: signos seguidos de mayúscula, apertura o emoji («11:00 a. m.» no se corta por dentro), dos puntos («quedó
# confirmado: OC-0003, …», lo que sigue es un dato y se conserva) o salto de línea.
# El lookbehind y los cuantificadores posesivos la dejan lineal con rachas largas de signos o espacios.
_CORTE = re.compile(r"(?<![.!?…])[.!?…]++(?=\s++[^a-z0-9áéíóúñ(])|:(?=\s)|\n++")
_HORA = re.compile(r"\b(\d{1,2})(?::(\d\d))?\s?([ap])\.?\s?m\b\.?")
_RELATIVO = frozenset({"hoy", "manana"})  # valen si la frase trae además la fecha, que sí se compara
_DIAS = frozenset({"lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"})
# «al apartamento 1»: el número de la lista que vio el cliente; la confirmación ya trae el nombre.
_DE_LA_LISTA = re.compile(r"\b(?:al|el|la|del) (\w+) \d\b(?![:/.,]\d)")
# «Listo, Camila, tu visita…»: el nombre del cliente no es un dato de la confirmación.
_SALUDO = re.compile(r"^\W*(\w+),\s+[A-ZÁÉÍÓÚÑ]\w+,")
_CODIGO = re.compile(r"\b[^\W\d_]+-\d+\b")  # «OC-0004»
# «quedó confirmado con el número de pedido OC-0007»: la palabra solo presenta el código, que sí se compara. Sobre `_plano`.
_PRESENTA_EL_CODIGO = re.compile(r"\bnumero (?:de (?:pedido|orden) )?(?=[a-z]+-\d)")
# Una fecha, una hora o un precio es una sola pieza: «12:00» no coincide con el 12 de «24/12/2026».
_PIEZA = re.compile(r"\d+(?:[:/.,\-]\d+)*|\w+")

_MONTO = r"(?P<signo>[^\w\s.,:;*]{1,2}|[A-Z]{1,3}\$?)?\s?(?P<monto>\d(?:[\d.,]*\d)?)(?:\s?(?:pesos|COP))?"
_TOTAL = re.compile(rf"\btotal(?: a pagar| del pedido)?[:*_]*\s?(?:es )?(?:de )?[*_]*{_MONTO}", re.IGNORECASE)
_RENGLON_TOTAL = re.compile(rf"[^\w$]*{_TOTAL.pattern}\W*", re.IGNORECASE)
_TRAMO_TOTAL = re.compile(rf",\s?(?:(?:por|con|para) un )?{_TOTAL.pattern}(?=\s*(?:[,;]|\.?\s*$|\.\s))", re.IGNORECASE)
# «2 arneses, por $130.000, con entrega…»: tras una coma, o tras la cantidad y el producto que abren el renglón.
_TRAMO_POR = re.compile(
    rf"(?P<antes>^[^\w¿]*\d+ [^\d,.;:$¿?]{{1,120}}?(?=\spor\s)|,)\s?por {_MONTO}(?: en total)?(?=\s*(?:[,;]|\.?\s*$|\.\s))",
    re.IGNORECASE,
)
# «… quedó confirmado. Total a pagar: $150.000.»: una frase que solo dice el total, al empezar el renglón o tras otra frase.
_FRASE_TOTAL = re.compile(
    rf"(?:^|(?<=[.!…✅✨\U0001F300-\U0001FAFF]))\s*+[*_]*(?:el )?{_TOTAL.pattern}[*_]*(?:\s*$|[.!]+[*_]*(?=\s|$)(?!\s+(?:ya |e |y )?inclu))",
    re.IGNORECASE,
)
_REBAJA = re.compile(r"\b(?:antes|descuento|ahorr\w+|rebaj\w+|en vez)\b", re.IGNORECASE)  # el monto se compara con otro
_RENGLON_CODIGO = re.compile(
    r"\W*(?:(?:n[uú]mero|n\.?[º°]) (?:de |del )?)?(?:pedido|orden)[:*_]+\s?[*_]*(?P<codigo>[^\W\d_]+-\d+)\W*", re.IGNORECASE
)


def _a_24_horas(m: re.Match[str]) -> str:
    """«1:00 p. m.» → «13:00»: una tool escribe «10:00» y el modelo «10:00 a. m.»."""
    return f"{int(m[1]) % 12 + (12 if m[3] == 'p' else 0)}:{m[2] or '00'}"


def _plano(texto: str) -> str:
    sin_tildes = "".join(c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c))
    return _HORA.sub(_a_24_horas, " ".join(sin_tildes.lower().split()))


def _piezas(plano: str) -> set[str]:
    return set(_PIEZA.findall(plano))


def _frases(texto: str) -> list[str]:
    """Los tramos del texto, en orden y sin perder nada: unidos dan el texto."""
    cortes = [0, *(m.end() for m in _CORTE.finditer(texto)), len(texto)]
    return [texto[a:b] for a, b in pairwise(cortes) if a < b]


def _clases(plano: str) -> set[str]:
    return {nombre for nombre, patron in _CLASES.items() if patron.search(plano)}


@dataclass(frozen=True)
class _Cierre:
    clases: set[str]
    objetos: set[str]
    piezas: set[str]


@lru_cache(maxsize=8)
def _patron_de(objetos: frozenset[str]) -> re.Pattern[str]:
    # Sin ninguno, un patrón que no encuentra nada: `(?:)` encontraría la palabra vacía.
    return re.compile(rf"\b({'|'.join(map(re.escape, sorted(objetos)))})s?\b" if objetos else r"(?!)")


def _cierre(confirmacion: str, objeto: re.Pattern[str]) -> _Cierre | None:
    """Lo que afirma la confirmación: hasta su primera oración con un verbo de cierre. Lo que sigue (datos de pago, «puede
    ser cancelada hasta…») no cuenta."""
    hasta = ""
    for frase in _frases(confirmacion):
        hasta += frase
        if clases := _clases(_plano(frase)):
            plano = _plano(hasta)
            return _Cierre(clases, set(objeto.findall(plano)), _piezas(plano))
    return None


def _repite(frase: str, cierre: _Cierre, objeto: re.Pattern[str]) -> bool:
    if "?" in frase or "http" in frase or _CONDICION.search(frase):
        return False
    if (saludo := _SALUDO.match(frase)) and _plano(saludo[1]) in _INTERJECCIONES:
        frase = frase[saludo.end() :]
    plano = _DE_LA_LISTA.sub(
        lambda m: m[0][:-2] if m[1] in cierre.piezas - _DIAS else m[0], _plano(frase)
    )
    plano = _PRESENTA_EL_CODIGO.sub("", plano)
    clases, objetos = _clases(plano), set(objeto.findall(plano))
    if not clases or _NEGACION.search(plano) or not objetos <= cierre.objetos:
        return False
    # «Tu visita quedó confirmada» repite «quedó para el…»; nunca una cancelación.
    if not (clases <= cierre.clases or (clases == {"confirmar"} and "cancelar" not in cierre.clases)):
        return False
    # Sin nombrar qué quedó hecho («quedó agendada»), no puede traer ninguna otra palabra («registré tus datos»).
    piezas = _piezas(plano)
    conocidas = _RELLENO | cierre.piezas if objetos else _RELLENO
    if piezas & _DIAS and any(p.isdigit() for p in piezas):
        conocidas |= _RELATIVO
    return all(p in conocidas or any(patron.fullmatch(p) for patron in _CLASES.values()) for p in piezas)


def _numero_suelto(frase: str, confirmacion: str) -> bool:
    """«OC-0004.»: solo un número de pedido y es el que la confirmación ya trae. Una fecha, una hora o un «sí» no cuentan:
    pueden encabezar una lista o contestar otra pregunta."""
    m = re.fullmatch(r"[^\w?:]*(\w+)-(\d+)[^\w?:]*", frase)
    return bool(m) and m[1].isalpha() and f"{m[1]}-{m[2]}" in _CODIGO.findall(confirmacion)


def _detalle_repetido(presenta: str, frase: str, cierre: _Cierre) -> bool:
    """«Tu cita quedó agendada: baño y peluquería el martes 5 de enero a las 10:00»: lo que sigue a los dos puntos, si
    cada palabra, fecha y hora ya está en la confirmación. Un dato de más, un enlace, una pregunta o un renglón que
    sigue en otro (una lista) se queda. Con una sola pieza («sí», «mañana») no se sabe a qué responde."""
    if not presenta.rstrip().endswith(":") or "\n" in presenta or "?" in frase or "http" in frase:
        return False
    if frase.count("\n") == 1 or _CONDICION.search(frase):
        return False
    plano = _plano(frase)
    piezas = _piezas(plano)
    # «el martes a las 5»: ese 5 puede ser el día de la confirmación y no la hora.
    if _NEGACION.search(plano) or re.search(r"\ba las? \d+\b(?!:)", plano):
        return False
    return len(piezas - _RELLENO) > 1 and piezas <= _RELLENO | cierre.piezas


def _solo_interjeccion(frase: str) -> bool:
    palabras = _piezas(_plano(frase))
    return bool(palabras) and palabras <= _INTERJECCIONES


def _valor(monto: str) -> str:
    """«65,000», «65.000» y «65.000,00» son el mismo monto: la tool y el modelo no usan el mismo separador."""
    m = re.fullmatch(r"(.*?)(?:[.,](\d{1,2}))?", monto)
    assert m is not None  # el patrón acepta cualquier texto de un renglón
    centavos = (m[2] or "").rstrip("0")
    return re.sub(r"\D", "", m[1]) + (f".{centavos}" if centavos else "")


def _abre_una_lista(m: re.Match[str], antes: Sequence[str]) -> bool:
    """El total es el punto de una lista («3. Total: …») o lo primero bajo «Resumen:»: quitarlo dejaría suelto lo demás."""
    if re.fullmatch(r"\W*\d+\.", m.string[: m.start()]):
        return True
    return not m.string[: m.start()].strip() and next((q for q in reversed(antes) if q.strip()), "").rstrip(" *_").endswith(":")


def _hueco(m: re.Match[str]) -> str:
    """Lo que queda en lugar de la frase del total. «… confirmado. 2 arneses» se leería como una sola frase (`_CORTE` no
    corta antes de un número), igual que «… confirmado 🎉 Gracias»: ahí queda un salto de línea."""
    antes, sigue = m.string[: m.start()].rstrip(), m.string[m.end() :].lstrip()
    return "\n" if antes and sigue and (antes[-1] not in ".!…" or re.match(r"[a-z0-9áéíóúñ(]", sigue)) else ""


def _sin_datos_repetidos(texto: str, confirmaciones: Sequence[str]) -> str:
    """El texto sin el total ni el número de pedido que la confirmación ya trae.

    Solo con una confirmación que diga un único total. Un renglón con algo más («Total: $65.000, incluye el domicilio») se
    queda, y también el precio de cada producto."""
    totales = [m for c in confirmaciones for m in _TOTAL.finditer(c)]
    if len(totales) != 1:
        return texto
    total, signo = _valor(totales[0]["monto"]), totales[0]["signo"]
    codigos = {codigo for c in confirmaciones for codigo in _CODIGO.findall(c)}

    def es_el_total(m: re.Match[str] | None) -> bool:
        return m is not None and _valor(m["monto"]) == total and m["signo"] in (None, signo)

    lineas, quedan = texto.split("\n"), list[str]()
    for n, linea in enumerate(lineas):
        codigo = _RENGLON_CODIGO.fullmatch(linea)
        if es_el_total(_RENGLON_TOTAL.fullmatch(linea)) or (codigo is not None and codigo["codigo"] in codigos):
            # «Resumen:» sin nada debajo quedaría suelto.
            presenta = next((q for q in reversed(quedan) if q.strip()), "").rstrip(" *_").endswith(":")
            if not presenta or (n + 1 < len(lineas) and lineas[n + 1].strip()):
                continue
        original, linea = linea, _TRAMO_TOTAL.sub(lambda m: "" if es_el_total(m) else m[0], linea)
        if not _REBAJA.search(linea):
            linea = _FRASE_TOTAL.sub(lambda m: _hueco(m) if es_el_total(m) and not _abre_una_lista(m, quedan) else m[0], linea)
            if original.strip() and not linea.strip():
                continue
            linea = linea if linea[:1] == original[:1] else linea.lstrip()
            linea = _TRAMO_POR.sub(lambda m: m["antes"].rstrip(",") if es_el_total(m) else m[0], linea)
        quedan.append(linea)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(quedan)) if len(quedan) < len(lineas) else "\n".join(quedan)


def _protegidas(texto: str, frases: Sequence[str], intactas: Sequence[str]) -> set[int]:
    """Las frases que forman parte de una confirmación que el texto ya trae literal."""
    tramos = [(i, i + len(t)) for t in intactas if (i := texto.find(t)) >= 0]
    fuera, inicio = set[int](), 0
    for n, frase in enumerate(frases):
        fin = inicio + len(frase)
        if any(a < fin and inicio < b for a, b in tramos):
            fuera.add(n)
        inicio = fin
    return fuera


def unir(
    texto: str,
    confirmaciones: Sequence[str],
    *,
    objetos: frozenset[str],
    intactas: Sequence[str] = (),
    al_final: bool = False,
) -> str:
    """El texto con cada confirmación una vez: en el lugar de la frase que la repetía o, si ninguna, al final.

    `intactas`: confirmaciones que el texto ya trae literales, que no se tocan. `al_final`: las confirmaciones van siempre
    al final (la imagen, como el QR de pago, sale en la última burbuja y debe quedar junto a sus datos). También va al final
    la que trae un bloque aparte, como los datos de una transferencia: el modelo suele anunciarlos («ahora te los paso»)."""
    objeto = _patron_de(objetos)
    cierres = [_cierre(c, objeto) for c in confirmaciones]
    # Con imagen o con un bloque aparte la confirmación va al final: el resumen del modelo se lee antes y se deja completo.
    if not (al_final or intactas or any("\n\n" in c for c in confirmaciones)):
        texto = _sin_datos_repetidos(texto, confirmaciones)
    frases = _frases(texto)
    protegidas = _protegidas(texto, frases, intactas)
    repite: dict[int, int] = {}
    for i, frase in enumerate(frases):
        anterior = frases[i - 1] if i else ""
        # «1. …» de una lista o «Visita: …»: quitar la frase dejaría suelto lo que la presenta.
        if i in protegidas or re.fullmatch(r"\s*\d+[.)]\s*", anterior):
            continue
        if anterior.endswith(":") and not _solo_interjeccion(anterior):
            continue
        n = next((n for n, c in enumerate(cierres) if c is not None and _repite(frase, c, objeto)), None)
        if n is None:
            continue
        repite[i] = n
        # «¡Listo! Tu visita quedó agendada. 🎉»: el «¡Listo!» y el emoji sueltos se van con su frase.
        previa = next((j for j in range(i - 1, -1, -1) if frases[j].strip()), None)
        if previa is not None and previa not in protegidas and _solo_interjeccion(frases[previa]):
            repite[previa] = n
        # «Tu pedido quedó confirmado: OC-0004.»: sin la frase que lo presenta, el número quedaría suelto.
        sig = i + 1
        dato = next((j for j in range(i + 1, min(i + 3, len(frases))) if frases[j].strip()), None)
        cierre = cierres[n]
        if dato is not None and dato not in protegidas and (
            _numero_suelto(frases[dato], confirmaciones[n])
            or (dato == i + 1 and cierre is not None and _detalle_repetido(frase, frases[dato], cierre))
        ):
            repite[dato], sig = n, dato + 1
        if sig < len(frases) and sig not in protegidas and frases[sig].strip() and not re.search(r"\w", frases[sig]):
            repite[sig] = n

    bloques, puestas = [""], set[int]()
    for i, frase in enumerate(frases):
        if i not in repite:
            bloques[-1] += frase
            continue
        if repite[i] not in puestas and not (al_final or "\n\n" in confirmaciones[repite[i]]):
            puestas.add(repite[i])
            bloques += [confirmaciones[repite[i]], ""]
        # El salto de línea con el que terminaba la frase sigue separando lo de antes y lo de después.
        if (salto := frase[len(frase.rstrip()) :]).count("\n") and not bloques[-1].endswith("\n"):
            bloques[-1] += salto
    bloques += [c for n, c in enumerate(confirmaciones) if n not in puestas]
    return "\n\n".join(b for b in (b.strip() for b in bloques) if b)
