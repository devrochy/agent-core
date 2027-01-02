"""Búsqueda por palabras (BM25) sobre las secciones de la wiki, en memoria (ADR-0240 §3).

Sin IA ni servicios externos: normaliza tildes, recorta terminaciones del español, suma sinónimos y corrige una
falta de ortografía cuando la palabra no existe en la wiki. El título pesa más que el texto.

`cobertura` dice qué parte de la pregunta aparece en la sección, de 0 a 1, contando más las palabras raras. Sirve
para decidir si vale la pena preguntarle al modelo: a diferencia del puntaje, no crece con el largo de la pregunta.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from core.ayuda.nivel import Nivel, alcanza

K1 = 1.2
B = 0.6
PESO_TITULO = 2.5
PESO_PAGINA = 0.8
PESO_SINONIMO = 0.7
PESO_CORRECCION = 0.8
LARGO_MINIMO_PARA_CORREGIR = 6
# Títulos que trae toda página por plantilla: resumen o rematan, pero rara vez explican cómo se hace algo.
GENERICAS = frozenset({"Objetivo", "Resultado esperado", "Solución de problemas"})
PESO_GENERICA = 0.7
PESO_TITULO_EXACTO = 0.4

_PALABRA = re.compile(r"[a-z0-9]+")
_VACIAS = frozenset(
    "a al algo algun alguna ante aqui asi aun cada como con cual cuales cuando cuanto cuanta cuantos cuantas de del "
    "desde donde dos e el ella ellas ellos en entre era eres es esa esas ese eso esos esta estan estas este esto estos "
    "estoy fue ha hace hacen hacer hago han has hasta hay he i la las le les lo los mas me mi mia mio mis mucho muy "
    "nada ni no nos nosotros o os otra otro otros para pero por porque pues que quien quiero quisiera se sea ser si sin "
    "sobre solo son soy su sus tal tambien tan te ti tiene tienen tengo todo toda todos todas tu tus u un una unas uno "
    "unos ustedes va van voy y ya yo mismo tenia tener estaba encontre encontrar querer necesito puedo puede pueden debo favor ayuda hola gracias sirve poder".split()
)
# De la más larga a la más corta: se quita solo la primera que cabe.
_TERMINACIONES = (
    "atorios atorio anzas anza amientos imientos amiento imiento aciones uciones adores adoras acion ucion iendo ando ador adora antes "
    "ables ibles able ible arlo arla erlo erla irlo irla arle erle irle arme erme irme aron ieron aba ada ado ida ido "
    "adas ados idas idos aste iste amos emos imos ara era ira ar er ir es as os an en a e o s"
).split()
_RAIZ_MINIMA = 3


@dataclass(frozen=True, slots=True)
class Seccion:
    id: str
    slug: str
    ancla: str
    pagina: str
    titulo: str
    acceso: str
    texto: str


@dataclass(frozen=True, slots=True)
class Hallazgo:
    seccion: Seccion
    puntaje: float
    cobertura: float


def raiz(palabra: str) -> str:
    """Raíz aproximada. «pruebo» y «probar» o «cierro» y «cerrar» quedan iguales."""
    for t in _TERMINACIONES:
        if palabra.endswith(t) and len(palabra) - len(t) >= _RAIZ_MINIMA:
            palabra = palabra[: -len(t)]
            break
    return palabra.replace("ue", "o").replace("ie", "e")


def palabras(texto: str) -> list[str]:
    plano = unicodedata.normalize("NFKD", texto.lower()).encode("ascii", "ignore").decode("ascii")
    return [p for p in _PALABRA.findall(plano) if p not in _VACIAS]


def terminos(texto: str) -> list[str]:
    return [raiz(p) for p in palabras(texto)]


def _a_una_falta(a: str, b: str) -> bool:
    """¿Se llega de una a la otra cambiando, sobrando, faltando o intercambiando una letra?"""
    if abs(len(a) - len(b)) > 1:
        return False
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    x, y = a[i:], b[i:]
    return x[1:] == y[1:] or x[1:] == y or x == y[1:] or (x[:2] == y[1::-1] and x[2:] == y[2:])


class Indice:
    """Índice invertido de una versión de la wiki. Inmutable: una versión nueva crea otro."""

    def __init__(self, secciones: Iterable[Seccion], sinonimos: Sequence[Sequence[str]] = ()) -> None:
        self.secciones = tuple(secciones)
        self._apariciones: dict[str, dict[int, int]] = defaultdict(dict)
        self._titulos: list[frozenset[str]] = []
        self._paginas: list[frozenset[str]] = []
        largos = []
        for i, s in enumerate(self.secciones):
            titulo, pagina = frozenset(terminos(s.titulo)), frozenset(terminos(s.pagina))
            # El título también cuenta como texto: sus palabras son parte de lo que explica la sección.
            texto = Counter([*terminos(s.texto), *titulo, *pagina])
            for t, n in texto.items():
                self._apariciones[t][i] = n
            self._titulos.append(titulo)
            self._paginas.append(pagina)
            largos.append(sum(texto.values()))
        medio = (sum(largos) / len(largos) if largos else 0) or 1
        self._norma = [K1 * (1 - B + B * largo / medio) for largo in largos]
        self._sinonimos: dict[str, set[str]] = defaultdict(set)
        for grupo in sinonimos:
            raices = {t for palabra in grupo for t in terminos(palabra)}
            for t in raices:
                self._sinonimos[t] |= raices - {t}
        # Para corregir faltas se comparan palabras completas: entre raíces cortas, «receta» sería «repetida».
        conocidas = {p for s in self.secciones for p in palabras(f"{s.pagina} {s.titulo} {s.texto}")}
        conocidas |= {p for grupo in sinonimos for palabra in grupo for p in palabras(palabra)}
        self._corregibles: dict[str, list[str]] = defaultdict(list)
        for p in sorted(conocidas):
            if len(p) >= LARGO_MINIMO_PARA_CORREGIR:
                self._corregibles[p[0]].append(p)

    def _rareza(self, formas: Iterable[str]) -> float:
        """Cuánto distingue una idea: se cuentan juntas todas sus formas. Por separado, un sinónimo que la wiki usa
        poco («bot») pesaría más que la palabra de siempre («agente»)."""
        n = len(set().union(*(self._apariciones.get(t, {}).keys() for t in formas)))
        return math.log(1 + (len(self.secciones) - n + 0.5) / (n + 0.5))

    def _variantes(self, palabra: str) -> dict[str, float]:
        """Las raíces de la wiki que valen por esta palabra, con cuánto vale cada una."""
        termino = raiz(palabra)
        bases = {termino: 1.0}
        desconocida = termino not in self._apariciones and termino not in self._sinonimos
        if desconocida and len(palabra) >= LARGO_MINIMO_PARA_CORREGIR:
            parecidas = (p for p in self._corregibles.get(palabra[0], ()) if _a_una_falta(palabra, p))
            bases |= {raiz(p): PESO_CORRECCION for p in parecidas}
        salida = dict(bases)
        for base, peso in bases.items():
            for s in self._sinonimos.get(base, ()):
                salida[s] = max(salida.get(s, 0.0), peso * PESO_SINONIMO)
        return {t: p for t, p in salida.items() if t in self._apariciones}

    def buscar(self, pregunta: str, nivel: Nivel, limite: int = 5) -> list[Hallazgo]:
        """Las secciones que mejor responden, de mejor a peor, sin las de un nivel superior."""
        puntajes: dict[int, float] = defaultdict(float)
        cubierto: dict[int, float] = defaultdict(float)
        en_titulo: dict[int, set[str]] = defaultdict(set)
        total = 0.0
        for termino, palabra in {raiz(p): p for p in palabras(pregunta)}.items():
            variantes = self._variantes(palabra)
            rareza = self._rareza(variantes or [termino])
            total += rareza
            # Cada palabra de la pregunta suma una vez por sección: la mejor de sus variantes.
            mejor: dict[int, tuple[float, float]] = {}
            for t, peso in variantes.items():
                for i, n in self._apariciones[t].items():
                    valor = n * (K1 + 1) / (n + self._norma[i])
                    if t in self._titulos[i]:
                        valor += PESO_TITULO
                        en_titulo[i].add(t)
                    elif t in self._paginas[i]:
                        valor += PESO_PAGINA
                    valor *= peso * rareza
                    if i not in mejor or valor > mejor[i][0]:
                        mejor[i] = (valor, peso)
            for i, (valor, peso) in mejor.items():
                puntajes[i] += valor
                cubierto[i] += peso * rareza
        hallazgos = []
        for i, puntaje in puntajes.items():
            s = self.secciones[i]
            if not alcanza(nivel, s.acceso):
                continue
            if s.titulo in GENERICAS:
                puntaje *= PESO_GENERICA
            elif en_titulo[i]:
                # Un título del que se preguntó casi todo («Eliminar un cliente») responde mejor que uno largo.
                puntaje *= 1 + PESO_TITULO_EXACTO * len(en_titulo[i]) / len(self._titulos[i])
            hallazgos.append(Hallazgo(s, puntaje, cubierto[i] / total))
        return sorted(hallazgos, key=lambda h: -h.puntaje)[:limite]
