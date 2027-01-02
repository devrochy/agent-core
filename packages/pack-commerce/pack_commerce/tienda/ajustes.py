"""Ajustar la tienda hablando (HU-TDA-17, ADR-0235): de una lista cerrada de cambios a la tienda y su diferencia.

La IA no devuelve una tienda: devuelve cambios. `aplicar` los pone sobre la configuración y deja intacto lo que no
nombran. La diferencia la calcula el servidor comparando antes y después, nunca con lo que diga la IA. Un cambio que no se
entiende se omite y se avisa; no tumba los demás.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, BeforeValidator, Field, ValidationError

from .composicion import _FONDOS, ProductoParaIA, _lista, _plano, _texto, paleta, promete
from .configuracion import (
    MAX_BLOQUES,
    UNICOS,
    BloqueAnuncio,
    BloqueCategorias,
    BloqueCuadricula,
    BloqueDestacados,
    BloquePortada,
    BloqueTextoImagen,
    ColoresTienda,
    ConfigTienda,
    Tipografia,
)
from .contraste import color_cercano, cumple, mezclar

PLAYBOOK = "ajustar_pagina"
MAX_PEDIDO = 500
_MAX_CAMBIOS = 30
_MAX_LISTA = 12
_HEX = re.compile(r"#[0-9a-f]{6}")

Motivo = Literal[
    "precios", "existencias", "productos", "politicas", "contacto", "entregas", "asistente", "nombre", "logo", "direccion",
    "preguntas", "publicar", "no_visto", "no_existe", "promesa", "limite", "no_entendido", "sin_foto",
]
# Lo que lee el dueño. Los tres últimos solo los pone el servidor.
MENSAJES: dict[Motivo, str] = {
    "precios": "Los precios se cambian en el catálogo.",
    "existencias": "Las existencias se cambian en el inventario.",
    "productos": "Los productos y sus fotos se cambian en el catálogo.",
    "politicas": "Las políticas se escriben en Ajustes, dentro de esta página.",
    "contacto": "Los datos de contacto se cambian en Secciones, dentro de esta página.",
    "entregas": "Las formas de entrega se eligen en Ajustes, dentro de esta página.",
    "asistente": "El asistente se configura en Ajustes, dentro de esta página.",
    "nombre": "El nombre se cambia en Marca, dentro de esta página.",
    "logo": "El logo se cambia en Marca, dentro de esta página.",
    "direccion": "La dirección web se cambia en Ajustes, dentro de esta página.",
    "preguntas": "Las preguntas frecuentes se escriben en Secciones, dentro de esta página.",
    "publicar": "Publicar y pausar se hacen con sus botones.",
    "no_visto": "No encontramos ese producto o esa categoría. Escribe su nombre como está en el catálogo.",
    "no_existe": "La tienda no tiene esa función.",
    "promesa": "La IA no afirma algo que nadie ha comprobado. Si es cierto, escribe la frase exacta en tu pedido.",
    "limite": "La tienda no admite otra sección como esa.",
    "no_entendido": "Una parte del cambio no se pudo hacer. Pídela con otras palabras.",
    "sin_foto": "Ese producto no tiene foto. Súbela en el catálogo.",
}

_PEDIBLES = list(MENSAJES)[:-3]
_SOLO_CODIGOS: dict[str, Any] = {"items": {"type": "string", "enum": _PEDIBLES}}

_Tipo = Literal["anuncio", "portada", "categorias", "destacados", "cuadricula", "texto_imagen"]
_CLASES: dict[str, type[BaseModel]] = {
    "anuncio": BloqueAnuncio, "portada": BloquePortada, "categorias": BloqueCategorias,
    "destacados": BloqueDestacados, "cuadricula": BloqueCuadricula, "texto_imagen": BloqueTextoImagen,
}
# Los textos de cada sección que se pueden cambiar. Contacto y preguntas, solo su título.
_TEXTOS: dict[str, tuple[str, ...]] = {
    "anuncio": ("texto",), "portada": ("titulo", "texto", "boton"), "categorias": ("titulo",), "destacados": ("titulo",),
    "cuadricula": ("titulo",), "texto_imagen": ("titulo", "texto"), "contacto": ("titulo",), "preguntas": ("titulo",),
}
# Lo que escribió el dueño no se borra: se oculta.
_SOLO_OCULTAR = ("texto_imagen", "preguntas", "contacto", "pie")
_LISTAS = {"destacados": "producto_ids", "categorias": "categoria_ids"}


# ------------------------------------------------------------------ lo que responde la IA
class Cambio(BaseModel):
    hacer: Annotated[str, BeforeValidator(lambda v: _texto(v) or "")] = Field(
        default="", description="aspecto, texto, opcion, lista, mover, mostrar, ocultar, quitar o agregar."
    )
    seccion: Annotated[str | None, BeforeValidator(_texto)] = Field(
        default=None, description="Alias de la sección. Vacío para `aspecto` y para los textos de toda la página."
    )
    campo: Annotated[str | None, BeforeValidator(_texto)] = Field(
        default=None,
        description="En `aspecto`: fondo, color_principal, color_acento, letra_titulos, letra_textos o bordes. En `texto`: titulo, "
        "texto o boton de una sección; sin sección, eslogan, buscadores_titulo o buscadores_descripcion. En `opcion`: foto, "
        "categoria, columnas o lado.",
    )
    valor: Annotated[str | None, BeforeValidator(lambda v: _texto(str(v) if isinstance(v, int) else v))] = Field(
        default=None, description="El valor nuevo. Vacío: quitar ese texto u opción."
    )
    tipo: Annotated[str | None, BeforeValidator(_texto)] = Field(
        default=None, description=f"Solo en `agregar`: {', '.join(get_args(_Tipo))}."
    )
    titulo: Annotated[str | None, BeforeValidator(_texto)] = Field(default=None, description="Solo en `agregar`.")
    texto: Annotated[str | None, BeforeValidator(_texto)] = Field(default=None, description="Solo en `agregar`.")
    categoria: Annotated[str | None, BeforeValidator(_texto)] = Field(
        default=None, description="Solo al agregar una cuadricula: alias de la categoría que muestra. Vacío: todo."
    )
    poner: Annotated[list[str], BeforeValidator(_lista)] = Field(
        default_factory=list, description="En `lista` y `agregar`: alias de productos o categorías que entran."
    )
    sacar: Annotated[list[str], BeforeValidator(_lista)] = Field(default_factory=list, description="En `lista`: los que salen.")
    primero: Annotated[list[str], BeforeValidator(_lista)] = Field(
        default_factory=list, description="En `lista`: los que pasan al comienzo, en este orden."
    )
    lugar: Annotated[str | None, BeforeValidator(_texto)] = Field(default=None, description="En `mover` y `agregar`: antes o despues.")
    de: Annotated[str | None, BeforeValidator(_texto)] = Field(default=None, description="Alias de la sección de referencia.")


def _solo_objetos(valor: Any) -> Any:
    return [v for v in valor if isinstance(v, dict)][:_MAX_CAMBIOS] if isinstance(valor, list) else []


class RespuestaAjuste(BaseModel):
    # Sin valor por defecto: una respuesta con otra forma es un error de formato, no «sin cambios».
    cambios: Annotated[list[Cambio], BeforeValidator(_solo_objetos)] = Field(description="Solo lo que se pidió, en orden.")
    no_se_puede: Annotated[list[str], BeforeValidator(_lista)] = Field(
        default_factory=list,
        description="Lo pedido que no está a tu alcance: solo estos códigos, sin frases.",
        json_schema_extra=_SOLO_CODIGOS,
    )


# ------------------------------------------------------------------ lo que se le manda
@dataclass(frozen=True)
class ContextoAjuste:
    # Fuera del `repr`: un error que lleve este objeto no arrastra lo que escribió el dueño.
    pedido: str = field(repr=False)
    config: ConfigTienda = field(repr=False)
    productos: Sequence[ProductoParaIA] = ()
    categorias: Sequence[tuple[uuid.UUID, str, bool]] = ()  # id, nombre y si es principal
    colores: Sequence[str] = ()  # los del logo
    voz: str = field(default="", repr=False)
    idioma: str = "es"

    def alias(self) -> dict[str, str]:
        """Qué id hay detrás de cada alias. Se guarda con la respuesta: al aplicarla, el catálogo pudo cambiar."""
        return {
            **{f"p{i}": str(p.id) for i, p in enumerate(self.productos, 1)},
            **{f"k{i}": str(c[0]) for i, c in enumerate(self.categorias, 1)},
        }

    def sin_foto(self) -> list[str]:
        return [str(p.id) for p in self.productos if not p.con_foto]

    def principales(self) -> list[str]:
        """Lo que muestra una sección de categorías cuando no se eligió ninguna."""
        return [str(c[0]) for c in self.categorias if c[2]]


def ids_en_pagina(config: ConfigTienda) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """Productos y categorías que la página ya nombra."""
    productos: list[uuid.UUID] = []
    categorias: list[uuid.UUID] = []
    for b in config.bloques:
        productos += getattr(b, "producto_ids", [])
        categorias += getattr(b, "categoria_ids", [])
        if getattr(b, "producto_id", None):
            productos.append(b.producto_id)  # type: ignore[union-attr, arg-type]
        if getattr(b, "categoria_id", None):
            categorias.append(b.categoria_id)  # type: ignore[union-attr, arg-type]
    return list(dict.fromkeys(productos)), list(dict.fromkeys(categorias))


def entrada(c: ContextoAjuste) -> str:
    """El mensaje para la IA. Sin precios, existencias, contacto, preguntas, políticas ni ids."""
    de_id = {v: k for k, v in c.alias().items()}

    def seccion(b: Any) -> dict[str, Any]:
        datos: dict[str, Any] = {"tipo": b.tipo, "visible": b.visible}
        for campo in _TEXTOS.get(b.tipo, ()):
            valor = getattr(b, campo)
            datos[campo] = valor.texto if campo == "boton" and valor else valor
        if campo_lista := _LISTAS.get(b.tipo):
            datos["muestra"] = [de_id[str(i)] for i in getattr(b, campo_lista) if str(i) in de_id] or "todas"
        if hasattr(b, "producto_id"):
            datos["foto"] = de_id.get(str(b.producto_id))
        if b.tipo == "cuadricula":
            datos |= {"categoria": de_id.get(str(b.categoria_id)) or "todas", "columnas": b.columnas}
        if b.tipo == "texto_imagen":
            datos["lado"] = b.imagen_a_la
        return datos

    tema = c.config.tema
    return json.dumps(
        {
            "pedido": c.pedido,
            "negocio": {"nombre": c.config.marca.nombre, "voz_de_marca": c.voz[:1_000], "idioma": c.idioma},
            "aspecto": {
                "fondo": tema.colores.fondo, "color_principal": tema.colores.primario, "color_acento": tema.colores.acento,
                "letra_titulos": tema.tipografia_titulos, "letra_textos": tema.tipografia_textos, "bordes": tema.bordes,
                "letras_que_hay": get_args(Tipografia), "bordes_que_hay": get_args(type(tema).model_fields["bordes"].annotation),
                "colores_del_logo": list(c.colores),
            },
            "pagina": {
                "eslogan": c.config.marca.eslogan,
                "buscadores_titulo": c.config.buscadores.titulo,
                "buscadores_descripcion": c.config.buscadores.descripcion,
            },
            "secciones": {f"s{i}": seccion(b) for i, b in enumerate(c.config.bloques, 1)},
            "categorias": {f"k{i}": nombre[:60] for i, (_, nombre, _p) in enumerate(c.categorias, 1)},
            "productos": {
                f"p{i}": {"nombre": p.nombre[:80], "categoria": p.categoria[:60], "foto": p.con_foto}
                for i, p in enumerate(c.productos, 1)
            },
            "esquema": RespuestaAjuste.model_json_schema(),
        },
        ensure_ascii=False,
    )


# ------------------------------------------------------------------ aplicar
class NoSeReconoce(Exception):
    """Una sección que el ajuste iba a cambiar ya no está como cuando se pidió."""


class _NoSePuede(Exception):
    def __init__(self, motivo: Motivo = "no_entendido") -> None:
        self.motivo: Motivo = motivo


@dataclass
class Ajuste:
    """Lo que se guarda de la respuesta: los cambios y a qué apuntaban sus alias."""

    pedido: str = field(repr=False)
    respuesta: RespuestaAjuste = field(repr=False)
    alias: Mapping[str, str]
    principales: Sequence[str] = ()
    sin_foto: Sequence[str] = ()  # productos que no la tenían al pedirlo


@dataclass
class Resultado:
    config: ConfigTienda = field(repr=False)
    origen: list[int | None]  # de qué sección de antes sale cada una; None = nueva
    motivos: list[Motivo] = field(default_factory=list)
    rechazados: list[str] = field(default_factory=list)  # textos que prometían algo: se quedó el que había
    dictados: set[tuple[int | None, str]] = field(default_factory=set)  # promesas del dueño: (sección o None, campo)
    textos: dict[str, str] = field(default_factory=dict, repr=False)  # los que escribió la IA, por campo


def _dictado(texto: str, pedido: str) -> bool:
    """Si es una cita exacta y seguida del pedido del dueño."""
    cita, todo = (" ".join(_plano(t).split()) for t in (texto, pedido))
    return re.search(rf"(?<!\w){re.escape(cita)}(?!\w)", todo) is not None


def _se_ve(color: str, fondo: str) -> str:
    return color_cercano(color, (fondo,), 1.5) or color


def _colores(actual: ColoresTienda, campo: str, valor: str) -> ColoresTienda:
    """Cambia un color y solo los que dependen de él para que todo se siga leyendo."""
    c = actual.model_dump()
    if campo == "fondo" and valor in _FONDOS:
        return paleta(valor, actual.primario, actual.acento, [actual.primario, actual.acento])
    if not _HEX.fullmatch(valor):
        raise _NoSePuede
    if campo == "fondo":
        superficie = mezclar(valor, 0 if cumple("#000000", (valor,)) else 255, 0.06)
        texto = color_cercano(actual.texto, (valor, superficie))
        if texto is None:
            raise _NoSePuede
        c |= {"fondo": valor, "superficie": superficie, "texto": texto}
        c["acento"] = color_cercano(actual.acento, (valor, superficie)) or texto
    if campo in ("fondo", "color_principal"):
        c["primario"] = _se_ve(actual.primario if campo == "fondo" else valor, c["fondo"])
        if not cumple(c["texto_primario"], (c["primario"],)):
            c["texto_primario"] = "#ffffff" if cumple("#ffffff", (c["primario"],)) else "#000000"
    if campo == "color_acento":
        c["acento"] = color_cercano(valor, (c["fondo"], c["superficie"])) or c["texto"]
    return ColoresTienda(**c)


class _Obra:
    """La tienda mientras se le aplican los cambios. Cada cambio entra completo o no entra."""

    def __init__(self, actual: ConfigTienda, base: ConfigTienda, ajuste: Ajuste) -> None:
        self.a = ajuste
        self.marca, self.tema, self.buscadores = actual.marca, actual.tema, actual.buscadores
        self.nombre = actual.marca.nombre
        self.bloques: list[tuple[str, int | None, Any]] = [
            (f"#{i}", i, b) for i, b in enumerate(actual.bloques)
        ]  # (alias, de dónde sale, sección)
        self.salida = Resultado(actual, [])
        self._dictados: set[tuple[str | None, str]] = set()
        self._agregadas = 0
        usados = {a for c in ajuste.respuesta.cambios for a in (c.seccion, c.de) if a}
        igual = actual.bloques == base.bloques
        for i, b in enumerate(base.bloques):
            if (alias := f"s{i + 1}") not in usados:
                continue
            donde = [i] if igual else [n for n, otro in enumerate(actual.bloques) if otro == b]
            if len(donde) != 1:
                raise NoSeReconoce
            self.bloques[donde[0]] = (alias, donde[0], actual.bloques[donde[0]])

    # ---- ayudantes
    def _pos(self, alias: str | None) -> int:
        if not alias or alias[0] in "#+":  # los pone este módulo: la IA no los puede usar
            raise _NoSePuede
        for n, (a, _, _b) in enumerate(self.bloques):
            if a == alias:
                return n
        raise _NoSePuede

    def _ids(self, alias: Sequence[str], letra: str) -> list[str]:
        ids = [self.a.alias[x] for x in alias if x.startswith(letra) and x in self.a.alias]
        if len(ids) < len(alias):
            raise _NoSePuede("no_visto")
        return ids

    def _revisar(self, donde: str | None, tipo: str, campo: str, valor: str) -> bool:
        """Si el texto se puede poner. Uno que promete algo, solo si lo dictó el dueño."""
        nombre = f"{'sobre' if tipo == 'texto_imagen' else tipo}.{campo}" if tipo else campo.replace("_", ".")
        dictado = _dictado(valor, self.a.pedido)
        promesa = promete(valor, self.nombre)
        if promesa and not dictado:
            self.salida.rechazados.append(nombre)
            return False
        self._dictados.discard((donde, campo))
        self.salida.textos.pop(nombre, None)
        if promesa:
            self._dictados.add((donde, campo))
        if not dictado:
            self.salida.textos[nombre] = valor
        return True

    def _cambiar(self, n: int, **valores: Any) -> None:
        alias, origen, b = self.bloques[n]
        self.bloques[n] = (alias, origen, type(b).model_validate({**b.model_dump(), **valores}))

    def _lugar(self, c: Cambio, defecto: int) -> int:
        if not c.de:
            return defecto
        return self._pos(c.de) + (c.lugar == "despues")

    # ---- los cambios
    def aspecto(self, c: Cambio) -> None:
        valor = (c.valor or "").lower()
        if c.campo in ("fondo", "color_principal", "color_acento"):
            cambio: dict[str, Any] = {"colores": _colores(self.tema.colores, c.campo, valor)}
        elif c.campo in ("letra_titulos", "letra_textos", "bordes"):
            cambio = {{"letra_titulos": "tipografia_titulos", "letra_textos": "tipografia_textos"}.get(c.campo, c.campo): valor}
        else:
            raise _NoSePuede
        self.tema = type(self.tema).model_validate({**self.tema.model_dump(), **cambio})

    def texto(self, c: Cambio) -> None:
        campo = c.campo or ""
        if not c.seccion:
            objeto = "marca" if campo == "eslogan" else "buscadores"
            if campo not in ("eslogan", "buscadores_titulo", "buscadores_descripcion"):
                raise _NoSePuede
            actual = getattr(self, objeto)
            nuevo = type(actual).model_validate({**actual.model_dump(), campo.removeprefix("buscadores_"): c.valor})
            if c.valor is None or self._revisar(None, "", campo, c.valor):
                setattr(self, objeto, nuevo)
            return
        n = self._pos(c.seccion)
        b = self.bloques[n][2]
        if campo not in _TEXTOS.get(b.tipo, ()):
            raise _NoSePuede("contacto" if b.tipo == "contacto" else "preguntas" if b.tipo == "preguntas" else "no_entendido")
        valor: Any = c.valor
        if campo == "boton" and valor:
            valor = {"destino": b.boton.destino if b.boton else "catalogo", "texto": valor}
        type(b).model_validate({**b.model_dump(), campo: valor})  # antes de anotar nada: puede no caber
        if c.valor is None or self._revisar(c.seccion, b.tipo, campo, c.valor):
            self._cambiar(n, **{campo: valor})

    def opcion(self, c: Cambio) -> None:
        n = self._pos(c.seccion)
        b = self.bloques[n][2]
        if c.campo == "foto" and hasattr(b, "producto_id"):
            producto = self._ids([c.valor], "p")[0] if c.valor else None
            if producto in self.a.sin_foto:  # se aplicaría y no se vería nada
                raise _NoSePuede("sin_foto")
            self._cambiar(n, producto_id=producto)
        elif c.campo == "categoria" and b.tipo == "cuadricula":
            todo = c.valor in (None, "todas")
            self._cambiar(n, categoria_id=None if todo else self._ids([c.valor or ""], "k")[0])
        elif c.campo == "columnas" and b.tipo == "cuadricula" and (c.valor or "").isdigit():
            self._cambiar(n, columnas=int(c.valor or 0))
        elif c.campo == "lado" and b.tipo == "texto_imagen":
            self._cambiar(n, imagen_a_la=c.valor)
        else:
            raise _NoSePuede

    def lista(self, c: Cambio) -> None:
        n = self._pos(c.seccion)
        b = self.bloques[n][2]
        if (campo := _LISTAS.get(b.tipo)) is None:
            raise _NoSePuede
        letra = "p" if b.tipo == "destacados" else "k"
        poner, sacar, primero = (self._ids(x, letra) for x in (c.poner, c.sacar, c.primero))
        hay = [str(i) for i in getattr(b, campo)] or list(self.a.principales if letra == "k" else ())
        quedan = [i for i in dict.fromkeys([*primero, *hay, *poner]) if i not in sacar]
        if not quedan:  # vacía significaría «todas»
            raise _NoSePuede
        if len(quedan) > _MAX_LISTA:
            raise _NoSePuede("limite")
        self._cambiar(n, **{campo: quedan})

    def mover(self, c: Cambio) -> None:
        if not c.de or c.de == c.seccion or c.lugar not in ("antes", "despues"):
            raise _NoSePuede
        self._pos(c.de)
        pieza = self.bloques.pop(self._pos(c.seccion))
        self.bloques.insert(self._lugar(c, 0), pieza)

    def mostrar(self, c: Cambio) -> None:
        self._cambiar(self._pos(c.seccion), visible=True)

    def ocultar(self, c: Cambio) -> None:
        self._cambiar(self._pos(c.seccion), visible=False)

    def quitar(self, c: Cambio) -> None:
        n = self._pos(c.seccion)
        if self.bloques[n][2].tipo in _SOLO_OCULTAR or len(self.bloques) == 1:
            return self.ocultar(c)
        self.bloques.pop(n)

    def agregar(self, c: Cambio) -> None:
        clase = _CLASES.get(c.tipo or "")
        if clase is None:
            raise _NoSePuede("no_existe")
        tipos = [b.tipo for _, _, b in self.bloques]
        if len(tipos) >= MAX_BLOQUES or (c.tipo in UNICOS and c.tipo in tipos):
            raise _NoSePuede("limite")
        datos: dict[str, Any] = {"tipo": c.tipo}
        if c.tipo in _LISTAS:
            datos[_LISTAS[c.tipo]] = self._ids(c.poner, "p" if c.tipo == "destacados" else "k")[:_MAX_LISTA]
        if c.tipo == "cuadricula" and c.categoria and c.categoria != "todas":
            datos["categoria_id"] = self._ids([c.categoria], "k")[0]
        textos = {k: v for k in _TEXTOS[c.tipo or ""] if (v := getattr(c, k, None))}
        if c.tipo == "anuncio" and not textos and c.titulo:  # solo tiene un texto: la IA a veces lo llama título
            textos = {"texto": c.titulo}
        clase.model_validate({**datos, **textos})
        self._agregadas += 1
        alias = c.seccion or f"+{self._agregadas}"
        if any(a == alias for a, _, _b in self.bloques):
            raise _NoSePuede
        datos |= {k: v for k, v in textos.items() if self._revisar(alias, c.tipo or "", k, v)}
        try:
            bloque = clase.model_validate(datos)
        except ValidationError:
            return None  # se rechazó un texto que la sección necesita: ya quedó anotado
        # Sin lugar, después de la portada: es lo primero que se ve sin taparla.
        defecto = 0 if c.tipo == "anuncio" else max((n + 1 for n, t in enumerate(tipos) if t in ("anuncio", "portada")), default=0)
        self.bloques.insert(self._lugar(c, defecto), (alias, None, bloque))
        return None

    def hacer(self, c: Cambio) -> None:
        if c.hacer not in ("aspecto", "texto", "opcion", "lista", "mover", "mostrar", "ocultar", "quitar", "agregar"):
            self.salida.motivos.append("no_entendido")
            return
        try:
            getattr(self, c.hacer)(c)
        except _NoSePuede as exc:
            self.salida.motivos.append(exc.motivo)
        except ValidationError:
            self.salida.motivos.append("no_entendido")


def _motivos(dichos: Sequence[str]) -> list[Motivo]:
    """Los códigos que dio la IA. Si explica con una frase, se busca su código al comienzo o al final («precios: …»); si no
    hay ninguno, se avisa igual: lo que no se hizo nunca se calla."""
    partes = [p.strip() for d in dichos for p in (_plano(d), *_plano(d).split(":"))]
    return [p for p in partes if p in _PEDIBLES] or (["no_entendido"] if dichos else [])  # type: ignore[return-value, list-item]


def aplicar(actual: ConfigTienda, base: ConfigTienda, ajuste: Ajuste) -> Resultado:
    """`actual` con los cambios puestos. `base` es la tienda que vio la IA: con ella se reconoce cada sección."""
    obra = _Obra(actual, base, ajuste)
    for c in ajuste.respuesta.cambios:
        obra.hacer(c)
    r = obra.salida
    r.config = ConfigTienda.model_validate(
        {
            **dict(actual),
            "marca": obra.marca,
            "tema": obra.tema,
            "buscadores": obra.buscadores,
            "bloques": [b for _, _, b in obra.bloques],
        }
    )
    r.origen = [o for _, o, _b in obra.bloques]
    posicion = {a: n for n, (a, _, _b) in enumerate(obra.bloques)}
    r.dictados = {(posicion[a] if a else None, campo) for a, campo in obra._dictados if a is None or a in posicion}
    r.motivos = list(dict.fromkeys([*_motivos(ajuste.respuesta.no_se_puede), *r.motivos]))
    r.rechazados = list(dict.fromkeys(r.rechazados))
    return r


# ------------------------------------------------------------------ la diferencia
class TiendaSeccionRef(BaseModel):
    tipo: str
    titulo: str | None = None
    lugar: int | None = Field(
        default=None, description="Su puesto en la página antes del cambio, desde 1: distingue dos iguales. Vacío: es nueva."
    )


class TiendaDiferencia(BaseModel):
    campo: str = Field(
        description="Un color (`tema.colores.primario`), `tema.tipografia_titulos`, `tema.tipografia_textos`, `tema.bordes`, "
        "`marca.eslogan`, `buscadores.titulo`, `buscadores.descripcion`, un campo de una sección (`titulo`, `texto`, `boton`, "
        "`visible`, `producto_id`, `producto_ids`, `categoria_id`, `categoria_ids`, `columnas`, `imagen_a_la`), o `agregada`, "
        "`quitada` y `orden`."
    )
    seccion: TiendaSeccionRef | None = Field(default=None, description="Vacía: es de toda la página.")
    antes: list[str | None] = Field(
        description="Vacía: no había. Productos y categorías van por su nombre; `null` si ya no se muestran."
    )
    despues: list[str | None] = Field(description="Vacía: se quita.")
    orden_antes: list[TiendaSeccionRef] = Field(default_factory=list, description="Solo en `orden`.")
    orden_despues: list[TiendaSeccionRef] = Field(default_factory=list, description="Solo en `orden`.")
    dictado: bool = Field(default=False, description="Es una cita del pedido: el dueño debe confirmar que es cierto.")


def _decir(valor: Any, nombres: Mapping[str, str]) -> list[str | None]:
    if valor is None:
        return []
    if isinstance(valor, dict):  # el botón
        return [valor["texto"]]
    if isinstance(valor, bool):
        return ["si" if valor else "no"]
    return [nombres.get(str(v)) if isinstance(v, uuid.UUID) else str(v) for v in (valor if isinstance(valor, list) else [valor])]


def _ref(b: Any, origen: int | None) -> TiendaSeccionRef:
    return TiendaSeccionRef(tipo=b.tipo, titulo=getattr(b, "titulo", None), lugar=None if origen is None else origen + 1)


def _hojas(datos: Mapping[str, Any], prefijo: str) -> dict[str, Any]:
    salida: dict[str, Any] = {}
    for k, v in datos.items():
        salida |= _hojas(v, f"{prefijo}{k}.") if isinstance(v, dict) else {f"{prefijo}{k}": v}
    return salida


def _de_pagina(config: ConfigTienda) -> dict[str, Any]:
    return {k: v for parte in ("tema", "marca", "buscadores") for k, v in _hojas(getattr(config, parte).model_dump(), f"{parte}.").items()}


def diferencia(antes: ConfigTienda, r: Resultado, nombres: Mapping[str, str]) -> list[TiendaDiferencia]:
    """Todo lo que cambia entre `antes` y el resultado. Lo que no sale aquí es idéntico."""
    salida: list[TiendaDiferencia] = []
    viejo, nuevo = _de_pagina(antes), _de_pagina(r.config)
    for campo in nuevo:
        if viejo[campo] != nuevo[campo]:
            suelto = campo.removeprefix("marca.").replace(".", "_")
            salida.append(
                TiendaDiferencia(
                    campo=campo, antes=_decir(viejo[campo], nombres), despues=_decir(nuevo[campo], nombres),
                    dictado=(None, suelto) in r.dictados,
                )
            )
    for n, (origen, b) in enumerate(zip(r.origen, r.config.bloques, strict=True)):
        previo = antes.bloques[origen].model_dump() if origen is not None else {}
        if origen is None:
            salida.append(TiendaDiferencia(campo="agregada", seccion=_ref(b, None), antes=[], despues=[]))
        for campo, valor in b.model_dump().items():
            vacio = origen is None and (valor in (None, []) or campo in ("tipo", "visible", "imagen_a_la"))
            if vacio or (origen is not None and previo[campo] == valor):
                continue
            salida.append(
                TiendaDiferencia(
                    campo=campo, seccion=_ref(antes.bloques[origen] if origen is not None else b, origen),
                    antes=_decir(previo.get(campo), nombres), despues=_decir(valor, nombres), dictado=(n, campo) in r.dictados,
                )
            )
    quedan = [o for o in r.origen if o is not None]
    salida += [
        TiendaDiferencia(campo="quitada", seccion=_ref(b, i), antes=[], despues=[]) for i, b in enumerate(antes.bloques) if i not in quedan
    ]
    if quedan != sorted(quedan) or None in r.origen:
        salida.append(
            TiendaDiferencia(
                campo="orden", antes=[], despues=[],
                orden_antes=[_ref(b, i) for i, b in enumerate(antes.bloques)],
                orden_despues=[_ref(b, o) for o, b in zip(r.origen, r.config.bloques, strict=True)],
            )
        )
    return salida


def huella(cambios: Sequence[TiendaDiferencia]) -> str:
    """Identifica la diferencia que se mostró: aplicar exige repetirla."""
    datos = json.dumps([c.model_dump() for c in cambios], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(datos.encode()).hexdigest()[:32]

