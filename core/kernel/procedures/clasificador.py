"""Clasificador de confirmación escrita: determinista y conservador (HU-AOS-09, ADR-0113).

Decide si el texto del cliente es una confirmación EXPLÍCITA de lo que el kernel le pidió
confirmar. El botón firmado sigue siendo la vía preferida (payload determinista, sin interpretar
texto); este clasificador cubre los canales sin botón y al cliente que escribe en vez de tocarlo.
Solo lo usa el motor, a través de `textos.confirmacion_alta`.

Precisión antes que cobertura: un falso "sí" ejecuta algo que compromete; un falso "no" solo hace
que el asistente vuelva a pedir la confirmación. Reglas, en orden:

1. Una pregunta (`?`, `¿`, `؟`, `‽`… sobre el texto en NFKC) nunca confirma ("¿confirmo?"), ni un
   texto con símbolos o letras no latinas que la normalización borraría ("confirmo ❌", "confirmo
   нет"); solo se toleran los emojis de aprobación (👍 ✅ 👌…).
2. Una frase exacta de `## si` del playbook `confirmacion` confirma (lo que aceptaba HU-AOS-05).
3. Si no, el texto confirma solo si:
   - no tiene más de `MAX_PALABRAS` palabras;
   - todas sus palabras (o frases de varias palabras) están en `nucleo`, `prefijos` o `cortesia`;
   - trae al menos una del `nucleo` (una marca de confirmación: "confirmo", "acepto", "correcto");
   - no trae ninguna de `negaciones`. Es redundante con la regla anterior, pero deja explícito que
     una frase con "no", "pero" o "espera" nunca confirma, aunque alguien amplíe el léxico.

Así "sí", "dale", "ok" o "listo" solos no confirman, porque no traen núcleo (decisión del dueño),
y cualquier palabra fuera del léxico tampoco ("sí, pero cambia el correo", "confirmo mañana").

   **Eco del resumen** (adenda 2026-10-24 de ADR-0113): con el texto del mensaje del kernel que el
   cliente está contestando (`eco`), las palabras de ese mensaje cuentan como `cortesia` (nunca como
   núcleo): «Sí, confirmo. Todo bien con el anual» confirma cuando el resumen decía «Premium anual».
   Solo vale lo que el cliente VIO: «confirmo el mensual» ante un resumen del anual sigue sin
   confirmar (la palabra no está en el eco). Las negaciones del léxico nunca se vuelven eco.

4. (Adenda 2026-10-12) Una frase exacta de `## si` con frases de `cortesia` intercaladas también
   confirma ("sí, está bien, gracias" → "si esta bien"), con las mismas guardas: todo en el
   léxico y ninguna negación. La cortesía nunca suma núcleo: "sí, gracias" sigue sin confirmar.

**Confirmación de un DATO** (`es_asentimiento`, adenda 2026-10-12 de ADR-0113): un dato que el
cliente acaba de dar no compromete nada (sin monto ni efecto), así que como respuesta inmediata a
la pregunta del kernel basta un asentimiento: "sí", "ok", "dale", "sí, el correo está bien". Usa
además las secciones `asiente_dato` y `objetos_de_dato` del léxico, que `es_confirmacion` NO lee:
"confirmo el correo" nunca confirma una acción con monto. Mismas guardas (pregunta, símbolos,
largo, negaciones). Solo lo usa el motor para una confirmación pendiente de tipo dato.

**«Sí» que contesta directo el resumen** (`es_si_directo`, adenda 2026-12-22 de ADR-0113, decisión
del dueño): "sí", "sí, gracias", "claro que sí". Sirve para una acción o una etapa SOLO cuando quien
llama comprobó que contesta el resumen que armó el kernel; `es_confirmacion` no cambia.

El léxico vive en el playbook del kernel `confirmacion` (invariante 3): aquí solo está la gramática.
Se mide con `tests/fixtures/confirmacion/etiquetado.jsonl`, sin LLM: el test exige precisión 1.0.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import cache

from core.kernel.tarjeta import RotulosInvalidos

MAX_PALABRAS = 8
# Signos de pregunta de cualquier escritura (se mira sobre el texto en NFKC: "？" → "?").
_PREGUNTA = frozenset("?¿؟‽⁇⁈⁉⸮;")
# Los únicos símbolos que se toleran: emojis de aprobación (y sus tonos de piel). Cualquier otro
# símbolo, o una letra fuera del alfabeto latino, descarta: la normalización los borraría en
# silencio ("confirmo ❌", "confirmo нет").
_EMOJIS_OK = frozenset("👍👌✅✔☑🙏🙌")
_TONOS = frozenset(chr(c) for c in range(0x1F3FB, 0x1F400))


def _solo_lo_legible(crudo: str) -> bool:
    """¿Todo lo que la normalización borraría es inofensivo (signos de puntuación, espacios,
    acentos, dígitos y los emojis de aprobación)?"""
    for c in crudo:
        cat = unicodedata.category(c)
        if cat.startswith("L"):
            base = unicodedata.normalize("NFKD", c)[0].lower()
            if not ("a" <= base <= "z" or base == "ñ"):
                return False
        elif cat in ("So", "Sk", "Sm", "Sc", "Cf", "Co", "Cn", "Cs"):
            if c not in _EMOJIS_OK and c not in _TONOS and c != "\ufe0f":
                return False
    return True
_SECCIONES = ("si", "nucleo", "prefijos", "cortesia", "negaciones", "asiente_dato", "objetos_de_dato",
              "si_directo", "acompana_si_directo", "repregunta", "corrige_dato", "pide_precio", "rechaza")


@dataclass(frozen=True)
class Lexico:
    exactas: frozenset[str]
    nucleo: frozenset[str]
    prefijos: frozenset[str]
    cortesia: frozenset[str]
    negaciones: frozenset[str]
    # Solo para confirmar un DATO (`es_asentimiento`), nunca una acción o una etapa.
    asiente_dato: frozenset[str] = frozenset()
    objetos_de_dato: frozenset[str] = frozenset()
    # Solo para un «sí» que contesta directo el resumen del kernel (`es_si_directo`).
    si_directo: frozenset[str] = frozenset()
    acompana_si_directo: frozenset[str] = frozenset()
    # Las únicas palabras, con el dato, de una pregunta del asistente que se puede cambiar por la del
    # kernel (`sin_la_repregunta`). Con su tilde: «que» sí, «qué» no.
    repregunta: frozenset[str] = frozenset()
    # Con una de estas, aun dentro de una pregunta, el cliente corrige el dato (`pregunta_sin_negar`).
    corrige_dato: frozenset[str] = frozenset()
    pide_precio: frozenset[str] = frozenset()
    # El cliente ya no quiere lo que se le pidió confirmar (`rechaza_lo_pedido`).
    rechaza: frozenset[str] = frozenset()

    @property
    def permitidas(self) -> frozenset[str]:
        return self.nucleo | self.prefijos | self.cortesia

    @property
    def permitidas_dato(self) -> frozenset[str]:
        return self.permitidas | self.asiente_dato | self.objetos_de_dato

    @property
    def largo_max_frase(self) -> int:
        return max((len(f.split()) for f in self.permitidas_dato | self.negaciones), default=1)


def parsear_lexico(contenido: str) -> Lexico:
    """Las cinco secciones del playbook `confirmacion`, normalizadas. Fail-closed: si falta una
    sección o queda vacía, lanza (lo cubre un test de CI)."""
    from core.kernel.procedures.textos import normalizar, secciones

    crudas = secciones(contenido)
    valores: dict[str, frozenset[str]] = {}
    for nombre in _SECCIONES:
        frases = frozenset(n for f in crudas.get(nombre, []) if (n := normalizar(f)))
        if not frases:
            raise RotulosInvalidos(f"el léxico de confirmación no tiene la sección {nombre}")
        valores[nombre] = frases
    lexico = Lexico(
        exactas=valores["si"], nucleo=valores["nucleo"], prefijos=valores["prefijos"],
        cortesia=valores["cortesia"], negaciones=valores["negaciones"],
        asiente_dato=valores["asiente_dato"], objetos_de_dato=valores["objetos_de_dato"],
        si_directo=valores["si_directo"], acompana_si_directo=valores["acompana_si_directo"],
        repregunta=frozenset(p.strip().lower() for p in crudas["repregunta"]),
        corrige_dato=valores["corrige_dato"], pide_precio=valores["pide_precio"],
        rechaza=valores["rechaza"],
    )
    permitidas = lexico.permitidas_dato | lexico.si_directo | lexico.acompana_si_directo
    choque = permitidas & lexico.negaciones
    if choque:
        raise RotulosInvalidos(f"frases permitidas y negadas a la vez: {sorted(choque)}")
    # Por palabra también: una frase permitida de varias palabras con una negación adentro ("no hay
    # problema") se tragaría el "no" al partir el texto (la frase más larga gana).
    sueltas = {n for n in lexico.negaciones if " " not in n}
    con_negacion = sorted(f for f in permitidas if sueltas & set(f.split()))
    if con_negacion:
        raise RotulosInvalidos(f"frases permitidas con una negación adentro: {con_negacion}")
    return lexico


@cache
def lexico() -> Lexico:
    from core.shared.playbooks import load_core_playbook

    return parsear_lexico(load_core_playbook("confirmacion"))


def _frases(palabras: list[str], conocidas: frozenset[str], largo_max: int) -> list[str] | None:
    """Parte las palabras en frases del léxico, la más larga primero. None si alguna palabra no
    está en ninguna frase conocida."""
    salida: list[str] = []
    i = 0
    while i < len(palabras):
        for n in range(min(largo_max, len(palabras) - i), 0, -1):
            candidata = " ".join(palabras[i : i + n])
            if candidata in conocidas:
                salida.append(candidata)
                i += n
                break
        else:
            return None
    return salida


def _normalizado_seguro(texto: str) -> str | None:
    """El texto normalizado, o None si nunca puede confirmar (vacío, pregunta o símbolos que la
    normalización borraría)."""
    from core.kernel.procedures.textos import normalizar

    crudo = unicodedata.normalize("NFKC", texto or "")
    norm = normalizar(crudo)
    if not norm or any(c in _PREGUNTA for c in crudo):
        return None  # una pregunta nunca confirma ("¿confirmo?")
    if not _solo_lo_legible(crudo):
        return None  # un símbolo o una letra que la normalización borraría ("confirmo ❌")
    return norm


# Tope de palabras del eco: es el resumen de un solo mensaje, no una conversación.
_MAX_PALABRAS_ECO = 120


def _palabras_del_eco(eco: str, lx: Lexico) -> frozenset[str]:
    """Las palabras del mensaje que el cliente contesta, sin las que el léxico trata como negación
    (ni sueltas ni dentro de una frase negada de varias palabras)."""
    from core.kernel.procedures.textos import normalizar

    if not eco:
        return frozenset()
    norm = normalizar(unicodedata.normalize("NFKC", eco))
    prohibidas = {palabra for frase in lx.negaciones for palabra in frase.split()}
    return frozenset(p for p in norm.split()[:_MAX_PALABRAS_ECO] if p not in prohibidas)


def _frases_sin_negacion(norm: str, conocidas: frozenset[str], lx: Lexico) -> list[str] | None:
    """Las frases del léxico del texto, o None si es largo, trae una palabra fuera del léxico o
    una negación (en cualquier parte descarta)."""
    palabras = norm.split()
    if len(palabras) > MAX_PALABRAS:
        return None
    frases = _frases(palabras, conocidas | lx.negaciones, lx.largo_max_frase)
    if frases is None or any(f in lx.negaciones for f in frases):
        return None
    return frases


def es_confirmacion(texto: str, lex: Lexico | None = None, eco: str = "") -> bool:
    """¿El texto es una confirmación explícita, con confianza alta? (acciones, etapas y datos)

    `eco`: el mensaje del kernel que el cliente contesta; sus palabras acompañan a una marca de
    confirmación (ver "Eco del resumen" arriba) pero nunca la reemplazan."""
    lx = lex if lex is not None else lexico()
    norm = _normalizado_seguro(texto)
    if norm is None:
        return False
    if norm in lx.exactas:
        return True
    frases = _frases_sin_negacion(norm, lx.permitidas | _palabras_del_eco(eco, lx), lx)
    if frases is None:
        return False
    if any(f in lx.nucleo for f in frases):
        return True
    # Regla 4: una frase exacta de `## si` con cortesía intercalada.
    resto = " ".join(f for f in frases if f not in lx.cortesia)
    return bool(resto) and resto in lx.exactas


def es_asentimiento(texto: str, lex: Lexico | None = None) -> bool:
    """¿El texto asiente a la confirmación de un DATO? (`sí`, `ok`, `sí, el correo está bien`).

    Nunca para una acción o una etapa: ahí rige `es_confirmacion`, más estricto."""
    lx = lex if lex is not None else lexico()
    if es_confirmacion(texto, lx):
        return True
    norm = _normalizado_seguro(texto)
    if norm is None:
        return False
    frases = _frases_sin_negacion(norm, lx.permitidas_dato, lx)
    if frases is None:
        return False
    return any(f in lx.nucleo or f in lx.prefijos or f in lx.asiente_dato for f in frases)


def es_si_directo(texto: str, lex: Lexico | None = None) -> bool:
    """¿El texto es un «sí» a secas (con cortesía)? No basta por sí solo: quien llama comprueba que
    contesta directo el resumen del kernel (`ejecucion._contesta_el_resumen`)."""
    lx = lex if lex is not None else lexico()
    norm = _normalizado_seguro(texto)
    if norm is None:
        return False
    frases = _frases_sin_negacion(norm, lx.si_directo | lx.prefijos | lx.acompana_si_directo, lx)
    return frases is not None and any(f in lx.si_directo for f in frases)


def pregunta_o_niega(texto: str, lex: Lexico | None = None) -> bool:
    """¿El texto trae una pregunta o una negación en cualquier parte? Lo usa el motor para no tapar la
    respuesta del modelo con una pregunta del kernel (adenda 2026-12-28, d, de ADR-0113)."""
    from core.kernel.procedures.textos import normalizar

    lx = lex if lex is not None else lexico()
    crudo = unicodedata.normalize("NFKC", texto or "")
    if any(c in _PREGUNTA for c in crudo):
        return True
    norm = f" {normalizar(crudo)} "
    return any(f" {n} " in norm for n in lx.negaciones)


_ENTRE_SIGNOS = re.compile(r"¿[^?]*\?")
_PRECIO = re.compile(r"\$\s?\d[\d.,]*")
_ENLACE = re.compile(r"https?://\S+")
# Seguida de mayúscula: «Cra. 5» no termina una oración.
_FIN_DE_ORACION = re.compile(r"(?<=[.!?…])\s+(?=[¿¡A-ZÁÉÍÓÚÑ])")


def _hay_pregunta(texto: str) -> bool:
    """Un signo de pregunta de verdad: ni el `;` ni los de un enlace (`?id=1`)."""
    return any(c in _PREGUNTA and c != ";" for c in _ENLACE.sub(" ", texto))


def pregunta_sin_negar(texto: str, lex: Lexico | None = None) -> bool:
    """¿El cliente pregunta algo sin negar ni corregir nada? «¿Llega mañana?» sí; «No, está mal. ¿Cuál
    tienen?» y «¿La cambias a la calle 50?» no: ahí el dato no es el que hay que volver a preguntar
    (adenda 2026-12-29, c, de ADR-0113)."""
    from core.kernel.procedures.textos import normalizar

    lx = lex if lex is not None else lexico()
    crudo = unicodedata.normalize("NFKC", texto or "")
    if not _hay_pregunta(crudo):
        return False
    todo, resto = f" {normalizar(crudo)} ", f" {normalizar(_ENTRE_SIGNOS.sub(' . ', crudo))} "
    return not any(f" {n} " in resto for n in lx.negaciones) and not any(f" {n} " in todo for n in lx.corrige_dato)


def rechaza_lo_pedido(texto: str, *, directo: bool, lex: Lexico | None = None) -> bool:
    """¿El cliente dice que no a lo que el kernel le pidió confirmar? (adenda 2026-12-31 de ADR-0113)

    Amplio a propósito, al revés que el «sí»: de más, solo cuesta volver a pedir la confirmación; de
    menos, deja vivo el botón de algo que el cliente no quiere. Una frase de `rechaza` vale siempre;
    cualquier otra negación («No», «espera», «mejor a las 4»), solo si `directo`: el mensaje contesta la
    petición del turno anterior. Preguntar sin negar nada («¿cuánto dura?») no rechaza."""
    from core.kernel.procedures.textos import normalizar

    lx = lex if lex is not None else lexico()
    norm = f" {normalizar(unicodedata.normalize('NFKC', texto or ''))} "
    if any(f" {f} " in norm for f in lx.rechaza):
        return True
    return directo and any(f" {n} " in norm for n in lx.negaciones) and not pregunta_sin_negar(texto, lx)


def _numeros(texto: str) -> list[str]:
    return re.findall(r"\d+", _PRECIO.sub(" ", _ENLACE.sub(" ", texto)))


def _seguidos(parte: list[str], todo: list[str]) -> bool:
    return any(todo[i:i + len(parte)] == parte for i in range(len(todo) - len(parte) + 1))


def _de_otro_valor(texto: str, valor: str, guardados: tuple[str, ...]) -> bool:
    """¿Trae números que no son del dato (`valor`, en su orden) ni de otro ya guardado? «calle 50 # 10-20»
    con la calle 10 guardada: una corrección que nadie guardó."""
    del_dato = _numeros(valor)
    otros = {n for g in guardados for n in _numeros(g)}
    # Un teléfono se guarda con indicativo: vale por el final.
    ajenos = [n for n in _numeros(texto) if n in del_dato or not (
        n in otros or (len(n) >= 7 and any(o.endswith(n) for o in otros)))]
    return not _seguidos(ajenos, del_dato)


def sin_la_repregunta(
    respuesta: str, rotulo: str, valor: str, *, cliente: str = "", guardados: tuple[str, ...] = (), lex: Lexico | None = None
) -> str | None:
    """La respuesta del modelo lista para llevar al final la pregunta del kernel por un dato (`rotulo`,
    `valor`), o None si no se pueden juntar (adenda 2026-12-29, c, de ADR-0113).

    Sin preguntas, la respuesta va entera. Si su única pregunta es lo último que dice y está hecha solo de
    palabras de `repregunta` y del dato («¿Confirmas la dirección…?», «¿Confirmas el pedido?»), se quita esa
    pregunta y nada más. None si pregunta otra cosa (el «sí» no se sabría a cuál contesta), si no dice nada
    más o si el cliente (`cliente`) o la respuesta traen otro valor que nadie guardó. `guardados`: los demás
    datos de la tarea."""
    from core.kernel.procedures.textos import normalizar

    lx = lex if lex is not None else lexico()
    texto = (respuesta or "").strip()
    if not texto or _de_otro_valor(cliente, valor, guardados):
        return None
    nombre = normalizar(rotulo)
    # Lo que sigue al nombre del dato, hasta la coma: «dirección: calle 50 # 10-20, con pago…».
    for parte in (p for o in _FIN_DE_ORACION.split(texto) for p in re.split(r"[,\n]", o)):
        if nombre and f" {nombre} " in f" {normalizar(parte)} " and _de_otro_valor(parte, valor, guardados):
            return None
    if not _hay_pregunta(texto):
        return texto
    if not texto.endswith("?"):
        return None
    inicio = texto.rfind("\n") + 1
    abre = texto.rfind("¿")
    if abre >= inicio:
        pregunta, antes = texto[abre:], texto[:abre].rstrip()
        if antes and antes[-1] in ",;":  # «Para seguir, ¿…?», «Llega en dos días, ¿…?»
            antes = antes[:-1] + ("." if len(antes) - max(antes.rfind(c) for c in "\n.!") > 25 else ":")
    else:
        pregunta = _FIN_DE_ORACION.split(texto[inicio:])[-1]
        antes = texto[: len(texto) - len(pregunta)].rstrip()
        if re.search(r"[,;:]", pregunta):
            return None  # sin «¿» no se sabe dónde empieza la pregunta: podría perderse la respuesta
    if not antes or _hay_pregunta(antes) or _de_otro_valor(pregunta, valor, ()):
        return None
    if set(_PRECIO.findall(pregunta)) - set(_PRECIO.findall(antes)) and set(normalizar(cliente).split()) & lx.pide_precio:
        return None  # el cliente preguntó el precio y solo iba en la pregunta: se perdería
    del_dato = {*nombre.split(), *normalizar(valor).split()}
    sin_tilde = {normalizar(p) for p in lx.repregunta}
    for palabra in re.findall(r"\w+", _PRECIO.sub(" ", pregunta).lower()):
        plana = normalizar(palabra)
        if palabra not in lx.repregunta and plana not in del_dato and not (palabra == plana and plana in sin_tilde):
            return None
    return antes


__all__ = ["MAX_PALABRAS", "Lexico", "es_asentimiento", "es_confirmacion", "es_si_directo", "lexico", "parsear_lexico",
           "pregunta_o_niega", "pregunta_sin_negar", "sin_la_repregunta"]
