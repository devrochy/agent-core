"""De las páginas de un manual de marca a colores, letras, tono y logo (HU-TDA-16, ADR-0235).

El PDF se abre en el navegador: aquí llega el texto de sus páginas o, si no tiene, hojas con cuatro páginas dibujadas.

**La IA señala y el servidor comprueba.** Cada dato trae su página, y el que no aparece en ella se descarta. Con texto los
colores ni siquiera los escribe la IA: el servidor los busca y ella elige por alias. Con imagen se confirman en los píxeles.
Nada de esto cambia la tienda: el dueño lo revisa y lo confirma.
"""

from __future__ import annotations

import io
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Annotated, Any, Literal, get_args

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)

from .colores import _de_a_uno, _distancia, _rgb, neutro
from .composicion import Letra, Tono, _lista, _objeto, _Texto
from .configuracion import Color, LogoId, Tipografia

PLAYBOOK = "leer_marca"
MAX_PAGINAS = 20
MAX_TEXTO = 5_000
MAX_TEXTO_IA = 40_000  # entre todas las páginas; los colores y las citas se buscan en el texto completo
MAX_HOJAS = 5
POR_HOJA = 4
MAX_COLORES = 5
MAX_ENCONTRADOS = 24
_MAX_PIXELES = 6_000_000
_TOLERANCIA = 40  # la IA calcula el color a ojo; el valor sale del pixel
_MINIMO = 0.001  # un color que ocupa menos del 0,1 % de la página es un borde
_LETRAS: tuple[Tipografia, ...] = tuple(x for x in get_args(Tipografia) if x != "sistema")

Modo = Literal["texto", "imagen"]


class HojaInvalida(ValueError):
    pass


# ------------------------------------------------------------------ lo que llega del navegador
class _Cerrado(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PaginaTexto(_Cerrado):
    numero: int = Field(ge=1, le=10_000)
    texto: Annotated[str, StringConstraints(max_length=MAX_TEXTO)] = ""


class LecturaIn(_Cerrado):
    """Las páginas elegidas, en orden. En `imagen` van sin texto y cada hoja lleva cuatro, de izquierda a derecha."""

    huella: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    modo: Modo
    paginas: list[PaginaTexto] = Field(min_length=1, max_length=MAX_PAGINAS)

    def numeros(self) -> list[int]:
        return [p.numero for p in self.paginas]


def hojas_de(paginas: int) -> int:
    return -(-paginas // POR_HOJA)


# ------------------------------------------------------------------ lo que se le muestra al dueño
class ColorLeido(BaseModel):
    color: Color
    pagina: int
    revisar: bool = Field(description="Salió de una imagen, de CMYK o sin que la IA lo señalara: hay que mirarlo.")


class LetraLeida(BaseModel):
    pedida: str = Field(description="La que nombra el manual.")
    tipografia: Tipografia = Field(description="La de la tienda: la misma o la más parecida.")
    es_la_misma: bool
    pagina: int
    revisar: bool


class TonoLeido(BaseModel):
    texto: str
    cita: str = Field(description="Lo que dice el manual.")
    pagina: int
    revisar: bool


class MarcaLeida(BaseModel):
    colores: list[ColorLeido] = Field(default_factory=list, description="El principal primero.")
    letra_titulos: LetraLeida | None = None
    letra_textos: LetraLeida | None = None
    tono: TonoLeido | None = None
    logo_pagina: int | None = Field(default=None, description="Dónde está el logo. Lo recorta el dueño.")
    sin_leer: list[int] = Field(default_factory=list, description="Páginas que la IA no pudo leer. Se puede pedir otra vez.")


class MarcaConfirmada(_Cerrado):
    """La marca como la dejó el dueño: con esto se generan las propuestas."""

    colores: list[Color] = Field(default_factory=list, max_length=MAX_COLORES, description="El principal primero.")
    letra_titulos: Letra | None = None
    letra_textos: Letra | None = None
    tono: Tono = ""
    logo: LogoId | None = None


# ------------------------------------------------------------------ lo que responde la IA
def _entero(valor: Any) -> int | None:
    if isinstance(valor, bool) or not isinstance(valor, int | float | str):
        return None
    try:
        return int(valor)
    except (ValueError, OverflowError):
        return None


_Pagina = Annotated[int | None, BeforeValidator(_entero)]


class _LetraIA(BaseModel):
    nombre: _Texto = Field(default=None, description="Como está escrita en el documento.")
    pagina: _Pagina = None
    parecida: _Texto = Field(default=None, description=f"La misma o la más parecida de: {', '.join(_LETRAS)}.")


class _TonoIA(BaseModel):
    texto: _Texto = Field(default=None, description="Cómo debe sonar la marca, en una o dos frases, hasta 250 caracteres.")
    cita: _Texto = Field(default=None, description="De 4 a 20 palabras seguidas copiadas tal cual de la página.")
    pagina: _Pagina = None


class _Comun(BaseModel):
    letra_titulos: Annotated[_LetraIA, BeforeValidator(_objeto)] = Field(default_factory=_LetraIA)
    letra_textos: Annotated[_LetraIA, BeforeValidator(_objeto)] = Field(default_factory=_LetraIA)
    tono: Annotated[_TonoIA, BeforeValidator(_objeto)] = Field(default_factory=_TonoIA)
    logo_pagina: _Pagina = Field(default=None, description="La página donde mejor se ve el logo solo.")


class RespuestaTexto(_Comun):
    colores: Annotated[list[str], BeforeValidator(_lista)] = Field(
        default_factory=list, description="Hasta 5 alias de `colores`: los de la marca, el principal primero."
    )


class _ColorIA(BaseModel):
    color: _Texto = Field(default=None, description="#rrggbb")
    pagina: _Pagina = None
    principal: Annotated[bool, BeforeValidator(lambda v: v is True)] = False


def _colores_ia(valor: Any) -> list[Any]:
    return [v for v in valor if isinstance(v, dict)][:10] if isinstance(valor, list) else []


class RespuestaHoja(_Comun):
    colores: Annotated[list[_ColorIA], BeforeValidator(_colores_ia)] = Field(
        default_factory=list, description="Hasta 5: los que el documento presenta como de la marca."
    )


# ------------------------------------------------------------------ colores escritos
_HEX = re.compile(r"(?<![\w#&])(#\s?)?([0-9a-fA-F]{6})(?!\w)|(?<![\w#&])#([0-9a-fA-F]{3})(?!\w)")
_ETIQUETA_HEX = re.compile(r"(?:hex|html|web)\w*\W{0,4}$", re.I)
_SEP = r"[\s,;:/|.·-]{1,4}"
_RGB = re.compile(rf"\brgb\W{{0,6}}(\d{{1,3}}){_SEP}(\d{{1,3}}){_SEP}(\d{{1,3}})(?!\d)", re.I)
_R_G_B = re.compile(r"\bR\W{0,3}(\d{1,3})\W{1,4}G\W{0,3}(\d{1,3})\W{1,4}B\W{0,3}(\d{1,3})(?!\d)", re.I)
_CMYK = re.compile(rf"\bcmyk\W{{0,6}}(\d{{1,3}})%?{_SEP}(\d{{1,3}})%?{_SEP}(\d{{1,3}})%?{_SEP}(\d{{1,3}})(?!\d)", re.I)
_C_M_Y_K = re.compile(
    r"\bC\W{0,3}(\d{1,3})\W{1,4}M\W{0,3}(\d{1,3})\W{1,4}Y\W{0,3}(\d{1,3})\W{1,4}K\W{0,3}(\d{1,3})(?!\d)", re.I
)


def _hex(valores: Iterable[float]) -> str:
    return "#" + "".join(f"{round(v):02x}" for v in valores)


def _exactos(texto: str) -> list[tuple[int, str]]:
    salida = []
    for m in _HEX.finditer(texto):
        almohadilla, seis, tres = m.groups()
        if tres:
            if not tres.isdigit():  # «#123» suele ser un número, no un color
                salida.append((m.start(), "#" + "".join(c * 2 for c in tres.lower())))
        # Sin «#» puede ser una palabra («facade») o una cantidad («150000»).
        elif almohadilla or _ETIQUETA_HEX.search(texto[max(0, m.start() - 12) : m.start()]) or (
            any(c.isdigit() for c in seis) and any(c.isalpha() for c in seis)
        ):
            salida.append((m.start(), "#" + seis.lower()))
    for patron in (_RGB, _R_G_B):
        for m in patron.finditer(texto):
            valores = [int(v) for v in m.groups()]
            if max(valores) <= 255:
                salida.append((m.start(), _hex(valores)))
    return salida


def _aproximados(texto: str) -> list[tuple[int, str]]:
    salida = []
    for patron in (_CMYK, _C_M_Y_K):
        for m in patron.finditer(texto):
            c, mg, y, k = (int(v) for v in m.groups())
            if max(c, mg, y, k) <= 100:
                salida.append((m.start(), _hex(255 * (1 - v / 100) * (1 - k / 100) for v in (c, mg, y))))
    return salida


def colores_escritos(paginas: Sequence[PaginaTexto]) -> list[ColorLeido]:
    """Los colores que el manual escribe, con su página. El CMYK cuenta solo donde no hay un valor exacto."""
    vistos: dict[str, ColorLeido] = {}
    for p in paginas:
        exactos = _exactos(p.texto)
        for _, color in sorted(exactos or _aproximados(p.texto)):
            anterior = vistos.get(color)
            if anterior is None or (anterior.revisar and exactos):
                vistos[color] = ColorLeido(color=color, pagina=p.numero, revisar=not exactos)
    return list(vistos.values())[:MAX_ENCONTRADOS]


# ------------------------------------------------------------------ comprobar contra el texto
def _junto(texto: str) -> str:
    """Solo letras y números, sin tildes: un PDF parte las palabras con espacios, guiones y saltos."""
    plano = unicodedata.normalize("NFKD", texto).casefold()
    return "".join(ch for ch in plano if ch.isalnum())


def _validado(tipo: Any, valor: str | None) -> Any:
    try:
        return TypeAdapter(tipo).validate_python(valor) if valor else None
    except ValidationError:
        return None


_PESOS = r"(?:thin|extra|ultra|light|book|regular|normal|medium|semi|demi|bold|black|heavy|italic|cursiva|negrita|variable|\d00)*"
_MISMA = {x: re.compile(rf"{x}{'(?:display)?' if x == 'playfair' else ''}{_PESOS}") for x in _LETRAS}
_PARECE_LOGO = re.compile(r"logo|isotipo|isologo|imagotipo|simbolo|symbol|wordmark|brandmark|emblem")


def _letra(ia: _LetraIA, paginas: Mapping[int, str | None]) -> LetraLeida | None:
    nombre = " ".join((ia.nombre or "").split())
    if ia.pagina not in paginas or not 2 <= len(nombre) <= 60 or not (buscada := _junto(nombre)):
        return None
    texto = paginas[ia.pagina]
    if texto is not None and buscada not in _junto(texto):
        return None
    misma = next((x for x, patron in _MISMA.items() if patron.fullmatch(buscada)), None)
    familia = next((x for x in _LETRAS if buscada.startswith(x)), None)  # «Roboto Slab» no es Roboto, pero se le acerca
    parecida = (ia.parecida or "").strip().lower()
    return LetraLeida(
        pedida=nombre,
        tipografia=misma or next((x for x in _LETRAS if x == parecida), familia or "inter"),
        es_la_misma=misma is not None,
        pagina=ia.pagina,
        revisar=misma is None or texto is None,
    )


def _tono(ia: _TonoIA, paginas: Mapping[int, str | None]) -> TonoLeido | None:
    texto: str | None = _validado(Tono, ia.texto)
    cita = " ".join((ia.cita or "").split())[:300]
    if ia.pagina not in paginas or not texto or len(cita.split()) < 3:
        return None
    pagina = paginas[ia.pagina]
    if pagina is not None and _junto(cita) not in _junto(pagina):
        return None
    return TonoLeido(texto=texto, cita=cita, pagina=ia.pagina, revisar=pagina is None)


def _logo(pagina: int | None, paginas: Mapping[int, str | None]) -> int | None:
    if pagina not in paginas:
        return None
    texto = paginas[pagina]
    return pagina if texto is None or _PARECE_LOGO.search(_junto(texto)) else None


def _resto(ia: _Comun, paginas: Mapping[int, str | None]) -> dict[str, Any]:
    return {
        "letra_titulos": _letra(ia.letra_titulos, paginas),
        "letra_textos": _letra(ia.letra_textos, paginas),
        "tono": _tono(ia.tono, paginas),
        "logo_pagina": _logo(ia.logo_pagina, paginas),
    }


def de_texto(ia: RespuestaTexto, paginas: Sequence[PaginaTexto]) -> MarcaLeida:
    escritos = colores_escritos(paginas)
    por_alias = _alias(escritos)
    colores = [por_alias[a] for a in dict.fromkeys(ia.colores) if a in por_alias][:MAX_COLORES]
    if not colores:  # la IA no señaló ninguno: los que hay, los vivos primero, para que el dueño decida
        colores = [c.model_copy(update={"revisar": True}) for c in sorted(escritos, key=lambda c: neutro(c.color))][:MAX_COLORES]
    return MarcaLeida(colores=colores, **_resto(ia, {p.numero: p.texto for p in paginas}))


# ------------------------------------------------------------------ comprobar contra la imagen
def limpiar_hoja(contenido: bytes) -> bytes:
    """La hoja abierta y vuelta a guardar: lo que quede es solo una imagen, sin metadatos ni datos añadidos."""
    from PIL import Image

    try:
        with _de_a_uno, Image.open(io.BytesIO(contenido), formats=("JPEG",)) as imagen:
            if imagen.width * imagen.height > _MAX_PIXELES or min(imagen.size) < 64:
                raise HojaInvalida
            salida = io.BytesIO()
            limpia = imagen.convert("RGB")
            limpia.info.clear()  # si no, Pillow vuelve a escribir el comentario y el perfil de color
            limpia.save(salida, "JPEG", quality=85)
    except Exception as exc:  # un archivo hostil puede hacer fallar al lector de muchas formas
        raise HojaInvalida from exc
    return salida.getvalue()


def _pixeles(contenido: bytes, casillas: Iterable[int]) -> dict[int, Counter[tuple[int, int, int]]]:
    """Los colores de cada casilla de la hoja, contados sobre una copia reducida sin mezclar tonos."""
    from PIL import Image

    with _de_a_uno, Image.open(io.BytesIO(contenido), formats=("JPEG",)) as imagen:
        chica = imagen.convert("RGB")
        chica.thumbnail((800, 800), Image.Resampling.NEAREST)
    medio_x, medio_y = chica.width // 2, chica.height // 2
    salida = {}
    for i in casillas:
        x, y = (i % 2) * medio_x, (i // 2) * medio_y
        datos = chica.crop((x, y, x + medio_x, y + medio_y)).tobytes()
        salida[i] = Counter(zip(datos[::3], datos[1::3], datos[2::3], strict=True))
    return salida


def _en_pixeles(color: str, cuenta: Counter[tuple[int, int, int]]) -> str | None:
    """El color de verdad que la IA quiso decir, o `None` si en esa página no hay nada parecido."""
    buscado = _rgb(color)
    cerca = Counter({c: n for c, n in cuenta.items() if _distancia(c, buscado) <= _TOLERANCIA})
    if sum(cerca.values()) < max(1, sum(cuenta.values()) * _MINIMO):
        return None
    return _hex(cerca.most_common(1)[0][0])


def de_hoja(ia: RespuestaHoja, contenido: bytes, paginas: Sequence[int]) -> tuple[MarcaLeida, list[str]]:
    """Lo que dice una hoja y cuáles de sus colores presentó como principales."""
    cuentas = _pixeles(contenido, range(len(paginas)))
    colores, principales = [], []
    for c in ia.colores:
        pedido: str | None = _validado(Color, c.color)
        if pedido is None or c.pagina not in paginas:
            continue
        real = _en_pixeles(pedido, cuentas[paginas.index(c.pagina)])
        if real is None or any(_distancia(_rgb(real), _rgb(x.color)) <= 12 for x in colores):
            continue
        colores.append(ColorLeido(color=real, pagina=c.pagina, revisar=True))
        if c.principal:
            principales.append(real)
    return MarcaLeida(colores=colores, **_resto(ia, dict.fromkeys(paginas))), principales


def juntar(hojas: Sequence[tuple[MarcaLeida, list[str]]], sin_leer: Sequence[int]) -> MarcaLeida:
    """Una sola marca: de cada dato, el primero que aparece; los colores principales van delante."""
    candidatos = [(c.color not in principales, c) for hoja, principales in hojas for c in hoja.colores]
    colores: list[ColorLeido] = []
    for _, c in sorted(candidatos, key=lambda x: x[0]):
        if not any(_distancia(_rgb(c.color), _rgb(x.color)) <= 12 for x in colores):
            colores.append(c)
    marcas = [m for m, _ in hojas]
    return MarcaLeida(
        colores=colores[:MAX_COLORES],
        letra_titulos=next((m.letra_titulos for m in marcas if m.letra_titulos), None),
        letra_textos=next((m.letra_textos for m in marcas if m.letra_textos), None),
        tono=next((m.tono for m in marcas if m.tono), None),
        logo_pagina=next((m.logo_pagina for m in marcas if m.logo_pagina), None),
        sin_leer=list(sin_leer),
    )


# ------------------------------------------------------------------ lo que se le manda
def _alias(colores: Sequence[ColorLeido]) -> dict[str, ColorLeido]:
    return {f"c{i}": c for i, c in enumerate(colores, 1)}


def entrada_texto(paginas: Sequence[PaginaTexto]) -> str:
    por_pagina = MAX_TEXTO_IA // len(paginas)
    return json.dumps(
        {
            "paginas": {str(p.numero): p.texto[:por_pagina] for p in paginas},
            "colores": {a: {"color": c.color, "pagina": c.pagina} for a, c in _alias(colores_escritos(paginas)).items()},
            "esquema": RespuestaTexto.model_json_schema(),
        },
        ensure_ascii=False,
    )


_LUGARES = ("arriba a la izquierda", "arriba a la derecha", "abajo a la izquierda", "abajo a la derecha")


def entrada_hoja(paginas: Sequence[int]) -> str:
    return json.dumps(
        {
            "paginas": {str(n): lugar for n, lugar in zip(paginas, _LUGARES, strict=False)},
            "esquema": RespuestaHoja.model_json_schema(),
        },
        ensure_ascii=False,
    )

