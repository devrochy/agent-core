"""De la respuesta de la IA a una tienda que se puede mostrar (HU-TDA-14, ADR-0235 §12).

La IA solo elige entre opciones cerradas y escribe textos cortos. Aquí el servidor arma lo demás: traduce los alias a
productos reales, calcula una paleta que se lee bien y cambia por el texto de la plantilla cualquier campo que prometa
algo que nadie comprobó. Precios, stock, políticas, contacto, entregas, asistente y nombre no están en su formato.

`fusionar` pone la parte de la IA sobre la configuración del dueño: lo suyo se conserva siempre.
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal, get_args

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
)

from .colores import neutro, parecidos
from .configuracion import (
    MAX_BLOQUES,
    BloqueCategorias,
    BloqueCuadricula,
    BloqueDestacados,
    BloquePortada,
    BloqueTextoImagen,
    BloqueTienda,
    BotonTienda,
    BuscadoresTienda,
    Color,
    ColoresTienda,
    ConfigTienda,
    Etiqueta,
    Linea,
    LogoId,
    Parrafo,
    TemaTienda,
    Tipografia,
    Titulo,
    _limpio,
    _texto_seguro,
)
from .contraste import color_cercano, contraste, cumple, mezclar

PLAYBOOK = "componer_pagina"
MAX_PRODUCTOS = 40
MAX_CATEGORIAS = 12
MAX_DESTACADOS = 8
DIRECCIONES = 2

Estilo = Literal["sobrio", "alegre", "elegante", "natural"]
_Fondo = Literal["claro", "suave", "oscuro"]
_FONDOS: tuple[_Fondo, ...] = get_args(_Fondo)
_SECCIONES = ("destacados", "categorias", "cuadricula", "sobre")

# Con qué se empieza si el logo no da colores o la IA elige una letra que no existe.
_COLORES_DE: dict[str, list[str]] = {
    "sobrio": ["#1f3a8a", "#475569"],
    "alegre": ["#d9480f", "#0f766e"],
    "elegante": ["#3b2f2f", "#8a6d3b"],
    "natural": ["#2f6b3a", "#8a5a2b"],
}
_LETRAS_DE: dict[str, tuple[Tipografia, Tipografia]] = {
    "sobrio": ("inter", "inter"),
    "alegre": ("poppins", "nunito"),
    "elegante": ("playfair", "lora"),
    "natural": ("nunito", "nunito"),
}


# ------------------------------------------------------------------ lo que responde el dueño
Letra = Literal["inter", "lora", "montserrat", "nunito", "playfair", "poppins", "roboto"]
Tono = Annotated[str, _limpio(0, 300), AfterValidator(_texto_seguro)]


class RespuestasTienda(BaseModel):
    """Las cuatro preguntas y la marca. Son datos para la IA, no instrucciones."""

    model_config = ConfigDict(extra="forbid")

    que_vende: Annotated[str, _limpio(1, 500)] = Field(description="Qué vende el negocio.")
    a_quien: Annotated[str, _limpio(0, 300)] = Field(default="", description="A quién le vende.")
    estilo: Estilo
    destacar: Annotated[str, _limpio(0, 300)] = Field(default="", description="Qué quiere que se vea primero.")
    logo: LogoId | None = Field(default=None, description="Un logo subido con `POST …/tienda/logo`. Vacío: el de la tienda.")
    colores: list[Color] = Field(default_factory=list, max_length=5, description="Colores de la marca, el principal primero.")

    # Lo que deja el manual de marca (HU-TDA-16), ya confirmado por el dueño.
    letra_titulos: Letra | None = Field(default=None, description="Las dos propuestas usan esta. Vacía: la elige la IA.")
    letra_textos: Letra | None = None
    tono: Tono = Field(default="", description="Cómo deben sonar los textos de la tienda. No cambia la voz del agente.")
    principal_fijo: bool = Field(default=False, description="Las dos propuestas usan el primer color como principal.")

    def paleta(self) -> list[str]:
        return list(dict.fromkeys(self.colores)) or _COLORES_DE[self.estilo]


# ------------------------------------------------------------------ lo que responde la IA
def _texto(valor: Any) -> str | None:
    return valor.strip() or None if isinstance(valor, str) else None


def _lista(valor: Any) -> list[str]:
    return [v for v in valor if isinstance(v, str)][:50] if isinstance(valor, list) else []


def _objeto(valor: Any) -> Any:
    return valor if isinstance(valor, dict) else {}


# Un dato suelto con otra forma no tumba la propuesta: queda vacío y se usa el de la plantilla.
_Texto = Annotated[str | None, BeforeValidator(_texto)]
_Lista = Annotated[list[str], BeforeValidator(_lista)]


class _Portada(BaseModel):
    titulo: _Texto = Field(default=None, description="Hasta 60 caracteres.")
    texto: _Texto = Field(default=None, description="Una frase, hasta 140 caracteres.")
    boton: _Texto = Field(default=None, description="Hasta 25 caracteres. Lleva al catálogo.")
    producto: _Texto = Field(default=None, description="Alias de un producto con foto.")


class _Destacados(BaseModel):
    titulo: _Texto = Field(default=None, description="Hasta 60 caracteres.")
    productos: _Lista = Field(default_factory=list, description="De 3 a 8 alias de productos.")


class _Sobre(BaseModel):
    titulo: _Texto = Field(default=None, description="Hasta 60 caracteres.")
    texto: _Texto = Field(default=None, description="Dos o tres frases sobre el negocio, hasta 400 caracteres.")


class _Buscadores(BaseModel):
    titulo: _Texto = Field(default=None, description="Hasta 60 caracteres.")
    descripcion: _Texto = Field(default=None, description="Hasta 150 caracteres.")


class DireccionIA(BaseModel):
    nombre: _Texto = Field(default=None, description="Dos o tres palabras que describen el aspecto.")
    letra_titulos: _Texto = Field(default=None, description=f"Una de: {', '.join(get_args(Tipografia))}.")
    letra_textos: _Texto = Field(default=None, description="Una de la misma lista.")
    bordes: _Texto = Field(default=None, description="rectos, suaves o redondos.")
    fondo: _Texto = Field(default=None, description="claro, suave (un tono de la marca) u oscuro.")
    color_principal: _Texto = Field(default=None, description="Alias de un color. Fondo de los botones.")
    color_acento: _Texto = Field(default=None, description="Alias de un color. Enlaces y precios.")
    orden: _Lista = Field(default_factory=list, description="Orden de: destacados, categorias, cuadricula, sobre.")
    eslogan: _Texto = Field(default=None, description="Hasta 90 caracteres.")
    portada: Annotated[_Portada, BeforeValidator(_objeto)] = Field(default_factory=_Portada)
    titulo_categorias: _Texto = Field(default=None, description="Hasta 60 caracteres.")
    destacados: Annotated[_Destacados, BeforeValidator(_objeto)] = Field(default_factory=_Destacados)
    titulo_productos: _Texto = Field(default=None, description="Hasta 60 caracteres.")
    sobre: Annotated[_Sobre, BeforeValidator(_objeto)] = Field(default_factory=_Sobre)
    buscadores: Annotated[_Buscadores, BeforeValidator(_objeto)] = Field(default_factory=_Buscadores)


class RespuestaIA(BaseModel):
    direcciones: list[DireccionIA] = Field(min_length=DIRECCIONES, max_length=DIRECCIONES)


# ------------------------------------------------------------------ lo que se le manda
@dataclass(frozen=True)
class ProductoParaIA:
    id: uuid.UUID
    nombre: str
    descripcion: str = ""
    categoria: str = ""
    con_foto: bool = False


@dataclass(frozen=True)
class Contexto:
    nombre: str
    respuestas: RespuestasTienda
    productos: Sequence[ProductoParaIA] = ()
    categorias: Sequence[str] = ()
    descripcion: str = ""
    voz: str = ""
    idioma: str = "es"
    sin_oscuro: bool = False  # el logo no se leería sobre un fondo oscuro

    def colores(self) -> dict[str, str]:
        return {f"c{i}": c for i, c in enumerate(self.respuestas.paleta(), 1)}

    def por_alias(self) -> dict[str, ProductoParaIA]:
        return {f"p{i}": p for i, p in enumerate(self.productos[:MAX_PRODUCTOS], 1)}


def entrada(c: Contexto) -> str:
    """El mensaje para la IA: solo datos en JSON y el formato de la respuesta. Sin precios, existencias ni ids."""
    r = c.respuestas
    return json.dumps(
        {
            "negocio": {
                "nombre": c.nombre,
                "que_vende": r.que_vende,
                "a_quien": r.a_quien,
                "destacar": r.destacar,
                "descripcion": c.descripcion[:1_000],
                "voz_de_marca": c.voz[:1_000],
                "tono": r.tono,
                "idioma": c.idioma,
            },
            "estilo": r.estilo,
            "colores": c.colores(),
            "ya_decidido": {
                "letra_titulos": r.letra_titulos, "letra_textos": r.letra_textos,
                "color_principal": "c1" if r.principal_fijo and r.colores else None,
            },
            "categorias": [n[:60] for n in c.categorias[:MAX_CATEGORIAS]],
            "productos": {
                alias: {
                    "nombre": p.nombre[:80], "descripcion": p.descripcion[:120], "categoria": p.categoria[:60],
                    "foto": p.con_foto,
                }
                for alias, p in c.por_alias().items()
            },
            "esquema": RespuestaIA.model_json_schema(),
        },
        ensure_ascii=False,
    )


# ------------------------------------------------------------------ textos
# Lo que nadie comprobó o que solo decide el dueño: cifras, precios, envíos, garantías, descuentos, premios y opiniones.
_PROMESA = re.compile(
    r"\d|[%$€£@]|\b(?:por ciento|cien|miles|mil|millones|decadas|siglos?|anos de experiencia"
    r"|envi(?:o|os|amos|an)|domicilios?|despach\w*|entreg\w*|contra ?entrega"
    r"|garanti\w*|devoluc\w*|devolv\w*|reembols\w*|cambios? sin"
    r"|descuentos?|promoc\w*|ofertas?|rebaj\w*|gratis|gratuit\w*|cupon\w*|cuotas|financia\w*|barat\w*|precios? (?:bajos?|imbatibles?)"
    r"|opinion\w*|resenas?|testimonios?|estrellas|calificad\w*|calificacion\w*|recomendad\w*|clientes (?:felices|satisfech\w*|contentos)"
    r"|premiad\w*|galardon\w*|certificad\w*|numero uno|lider\w*|(?:el|la|los|las) mejor(?:es)?"
    r"|cura|curan|adelgaz\w*|medicinal\w*"
    r"|free|shipping|delivery|discounts?|sale|warrant\w*|guarant\w*|refunds?|reviews?|best)\b"
)


def _plano(texto: str) -> str:
    sin_tildes = unicodedata.normalize("NFKD", texto)
    return "".join(ch for ch in sin_tildes if not unicodedata.combining(ch)).casefold()


def promete(texto: str, marca: str) -> bool:
    """Si el texto afirma algo que solo el dueño puede afirmar. El nombre de la marca puede llevar cifras."""
    plano = _plano(texto)
    if nombre := _plano(marca).strip():
        plano = re.sub(rf"(?<!\w){re.escape(nombre)}(?!\w)", " ", plano)
    return _PROMESA.search(plano) is not None


class _Textos:
    """Revisa cada texto con las reglas de su campo y anota los que quedaron y los que hubo que cambiar."""

    def __init__(self, marca: str) -> None:
        self._marca = marca
        self.cambiados: list[str] = []
        self.quedaron: dict[str, str] = {}

    def tomar(self, campo: str, valor: str | None, tipo: Any, plantilla: Any = None) -> Any:
        if valor is None:
            return plantilla
        try:
            limpio = TypeAdapter(tipo).validate_python(valor)
        except ValidationError:
            limpio = None
        if limpio is None or promete(limpio, self._marca):
            self.cambiados.append(campo)
            return plantilla
        self.quedaron[campo] = limpio
        return limpio


# ------------------------------------------------------------------ colores
def paleta(fondo: str, principal: str, acento: str, marca: Sequence[str] = ()) -> ColoresTienda:
    """Los seis colores del tema a partir de los de la marca. Siempre cumple el contraste que exige guardar."""
    if fondo == "oscuro":
        base, superficie, texto = mezclar(principal, 0, 0.88), mezclar(principal, 0, 0.8), "#f5f5f5"
    elif fondo == "suave":
        base, superficie, texto = mezclar(principal, 255, 0.95), mezclar(principal, 255, 0.88), "#1a1a1a"
    else:
        base, superficie, texto = "#ffffff", "#f5f5f5", "#1a1a1a"
    fondos = (base, superficie)
    # Un botón del color del fondo no se ve: se busca otro de la marca.
    boton = next((c for c in (principal, *marca) if contraste(c, base) >= 1.5), texto)
    return ColoresTienda(
        fondo=base,
        superficie=superficie,
        texto=texto,
        primario=boton,
        texto_primario="#ffffff" if cumple("#ffffff", (boton,)) else "#000000",
        acento=color_cercano(acento, fondos) or texto,
    )


# ------------------------------------------------------------------ composición
class ParteIA(BaseModel):
    """Lo que la IA aporta a una tienda. Se guarda en la generación para volver a ponerlo sobre otro borrador."""

    nombre: str
    tema: TemaTienda
    eslogan: str | None = None
    buscadores: BuscadoresTienda = Field(default_factory=BuscadoresTienda)
    bloques: list[BloqueTienda]
    reemplazos: list[str] = Field(default_factory=list, description="Textos de la IA que se cambiaron por los de la plantilla.")
    textos: dict[str, str] = Field(default_factory=dict, description="Los que sí escribió la IA, por campo.")


def _de_lista(valor: str | None, opciones: Sequence[str], defecto: str) -> Any:
    return valor.lower() if valor and valor.lower() in opciones else defecto


def se_nota(color: str, fondo: str) -> bool:
    """Si `paleta` lo deja como color de la portada y los botones, en vez de buscar otro."""
    return paleta(fondo, color, color, [color]).primario == color


def _componer(d: DireccionIA, c: Contexto, numero: int, usados: set[tuple[str, str]]) -> ParteIA:
    textos = _Textos(c.nombre)
    colores, productos = c.colores(), c.por_alias()
    todos = list(colores.values())
    fijo = c.respuestas.principal_fijo and bool(c.respuestas.colores)
    principal = todos[0] if fijo else colores.get(d.color_principal or "", todos[0])
    acento = colores.get(d.color_acento or "", todos[-1])
    fondos = [f for f in _FONDOS if f != "oscuro" or not c.sin_oscuro]
    fondo = _de_lista(d.fondo, fondos, "claro")
    # La portada va del color principal: con el mismo, las dos se parecen a primera vista. Si la marca tiene otro, se usa.
    vistos = [p for _, p in usados]
    if not fijo and any(parecidos(principal, v) for v in vistos):
        otro = next(
            (o for o in todos if not neutro(o) and se_nota(o, fondo) and not any(parecidos(o, v) for v in vistos)), None
        )
        if otro:
            principal, acento = otro, principal
    while (fondo, principal) in usados:  # dos propuestas con los mismos colores no son dos propuestas
        fondo = fondos[(fondos.index(fondo) + 1) % len(fondos)]
    if fijo and not se_nota(principal, fondo):  # un color muy claro solo se ve sobre oscuro
        fondo = next((f for f in fondos if se_nota(principal, f) and (f, principal) not in usados), fondo)
    usados.add((fondo, principal))
    letras = get_args(Tipografia)
    titulos, cuerpo = _LETRAS_DE[c.respuestas.estilo]

    foto = productos.get(d.portada.producto or "")
    portada = BloquePortada(
        tipo="portada",
        titulo=textos.tomar("portada.titulo", d.portada.titulo, Titulo, c.nombre),
        texto=textos.tomar("portada.texto", d.portada.texto, Linea),
        boton=BotonTienda(texto=textos.tomar("portada.boton", d.portada.boton, Etiqueta, "Ver los productos")),
        producto_id=foto.id if foto and foto.con_foto else None,
    )
    elegidos = list(dict.fromkeys(productos[a].id for a in d.destacados.productos if a in productos))
    if not elegidos:
        elegidos = [p.id for p in sorted(productos.values(), key=lambda p: not p.con_foto)][:4]
    sobre = textos.tomar("sobre.texto", d.sobre.texto, Parrafo)
    secciones: dict[str, Any] = {
        "destacados": elegidos
        and BloqueDestacados(
            tipo="destacados",
            titulo=textos.tomar("destacados.titulo", d.destacados.titulo, Titulo, "Destacados"),
            producto_ids=elegidos[:MAX_DESTACADOS],
        ),
        "categorias": len(c.categorias) > 1
        and BloqueCategorias(
            tipo="categorias", titulo=textos.tomar("categorias.titulo", d.titulo_categorias, Titulo, "Categorías")
        ),
        "cuadricula": BloqueCuadricula(
            tipo="cuadricula", titulo=textos.tomar("cuadricula.titulo", d.titulo_productos, Titulo, "Productos")
        ),
        "sobre": sobre
        and BloqueTextoImagen(
            tipo="texto_imagen", titulo=textos.tomar("sobre.titulo", d.sobre.titulo, Titulo), texto=sobre
        ),
    }
    orden = [s for s in dict.fromkeys(d.orden) if s in _SECCIONES]
    orden += [s for s in _SECCIONES if s not in orden]
    nombre = textos.tomar("nombre", d.nombre, Etiqueta, f"Propuesta {numero}")
    return ParteIA(
        nombre=nombre,
        tema=TemaTienda(
            colores=paleta(fondo, principal, acento, todos),
            tipografia_titulos=c.respuestas.letra_titulos or _de_lista(d.letra_titulos, letras, titulos),
            tipografia_textos=c.respuestas.letra_textos or _de_lista(d.letra_textos, letras, cuerpo),
            bordes=_de_lista(d.bordes, ("rectos", "suaves", "redondos"), "suaves"),
        ),
        eslogan=textos.tomar("eslogan", d.eslogan, Linea),
        buscadores=BuscadoresTienda(
            titulo=textos.tomar("buscadores.titulo", d.buscadores.titulo, Annotated[Titulo, Field(max_length=60)]),
            descripcion=textos.tomar("buscadores.descripcion", d.buscadores.descripcion, Linea),
        ),
        bloques=[portada, *(secciones[s] for s in orden if secciones[s])],
        reemplazos=[r for r in textos.cambiados if r != "nombre"],
        textos={campo: texto for campo, texto in textos.quedaron.items() if campo != "nombre"},
    )


def componer(respuesta: RespuestaIA, contexto: Contexto) -> list[ParteIA]:
    usados: set[tuple[str, str]] = set()
    return [_componer(d, contexto, i, usados) for i, d in enumerate(respuesta.direcciones, 1)]


# ------------------------------------------------------------------ fusión con lo del dueño
_DEL_DUENO_ABAJO = ("texto_imagen", "preguntas", "contacto", "pie")
# Si no cabe todo, se quita primero lo de la IA y en este orden.
_SE_RECORTA = ("texto_imagen", "categorias", "destacados", "cuadricula", "portada")


def _sin_visible(bloque: Any) -> dict[str, Any]:
    return bloque.model_dump(exclude={"visible"})


def fusionar(
    config: ConfigTienda, parte: ParteIA, *, logo: str | None = None, partes: Sequence[ParteIA] = ()
) -> ConfigTienda:
    """La tienda del dueño con el aspecto, la portada y las secciones de catálogo de `parte`.

    Conserva su nombre, anuncio, textos propios, preguntas, contacto, pie, políticas, entregas, asistente y ajustes del
    catálogo. `partes`: las propuestas de esta generación y de la que esté puesta; el texto sobre el negocio de una de ellas no es del dueño,
    así que elegir otra lo cambia."""
    de_la_ia = [_sin_visible(b) for p in partes for b in p.bloques if b.tipo == "texto_imagen"]
    propios = [
        b for b in config.bloques if b.tipo in ("anuncio", *_DEL_DUENO_ABAJO) and _sin_visible(b) not in de_la_ia
    ]
    nuevos = list(parte.bloques)
    if any(b.tipo == "texto_imagen" for b in propios):
        nuevos = [b for b in nuevos if b.tipo != "texto_imagen"]
    for tipo in _SE_RECORTA:
        if len(propios) + len(nuevos) <= MAX_BLOQUES:
            break
        nuevos = [b for b in nuevos if b.tipo != tipo]
    anuncio = [b for b in propios if b.tipo == "anuncio"]
    abajo = [b for b in propios if b.tipo != "anuncio"]
    return ConfigTienda(
        marca=config.marca.model_copy(
            update={"eslogan": parte.eslogan or config.marca.eslogan, "logo": logo or config.marca.logo}
        ),
        tema=parte.tema,
        bloques=[*anuncio, *nuevos, *abajo],
        catalogo=config.catalogo,
        politicas=config.politicas,
        buscadores=config.buscadores.model_copy(update=parte.buscadores.model_dump(exclude_none=True)),
        asistente=config.asistente,
        compra=config.compra,
    )
