"""Contrato de configuración de la tienda (HU-TDA-01, ADR-0235 §1).

La tienda es una sola aplicación: lo que cambia por negocio es este JSON. La lista de campos, bloques, tipografías y
largos es cerrada (`extra="forbid"`): no hay HTML, CSS, scripts, enlaces externos, precios ni stock. Los textos son
datos: quien los pinta los escapa.

**Regla de versiones:** `schema_version` sube si cambia el significado de un campo, se quita uno o se aprieta una
validación. Agregar un campo opcional o un bloque no la sube. Una configuración publicada debe seguir leyéndose:
`leer` aplica las migraciones y omite los bloques y los campos que no conoce: así una versión anterior del backend
también lee lo que guardó una más nueva. La entrada sí es estricta.
"""

from __future__ import annotations

import copy
import re
import uuid
from collections.abc import Callable, Mapping
from typing import Annotated, Any, Literal, get_args

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
)

from .contraste import color_cercano, cumple

ESQUEMA_VIGENTE = 1

_ETIQUETA = re.compile(r"<\s*[!/?a-z]", re.IGNORECASE)
_ENLACE = re.compile(r"(?:\b[a-z][a-z0-9+.-]*://|\bwww\.|\b(?:javascript|vbscript|data)\s*:\s*\S)", re.IGNORECASE)
# Controles y marcas invisibles o de dirección: sirven para esconder o voltear texto.
_INVISIBLES = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b\u200e\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


def _texto_seguro(valor: str) -> str:
    valor = valor.replace("\r\n", "\n")
    if _ETIQUETA.search(valor):
        raise ValueError("No se admite HTML ni código: escribe solo texto.")
    if _ENLACE.search(valor):
        raise ValueError("No se admiten enlaces dentro del texto.")
    if _INVISIBLES.search(valor):
        raise ValueError("Tiene caracteres invisibles que no se admiten.")
    return valor


def _una_linea(valor: str) -> str:
    if "\n" in valor or "\t" in valor:
        raise ValueError("Debe ir en una sola línea.")
    return valor


def _limpio(minimo: int, maximo: int) -> StringConstraints:
    return StringConstraints(strip_whitespace=True, min_length=minimo, max_length=maximo)


Titulo = Annotated[str, _limpio(1, 80), AfterValidator(_texto_seguro), AfterValidator(_una_linea)]
Etiqueta = Annotated[str, _limpio(1, 30), AfterValidator(_texto_seguro), AfterValidator(_una_linea)]
Linea = Annotated[str, _limpio(1, 160), AfterValidator(_texto_seguro), AfterValidator(_una_linea)]
Parrafo = Annotated[str, _limpio(1, 1_000), AfterValidator(_texto_seguro)]
TextoLargo = Annotated[str, _limpio(1, 5_000), AfterValidator(_texto_seguro)]
Color = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, pattern=r"^#[0-9a-fA-F]{6}$")]
Telefono = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\+?[0-9 ()-]{7,20}$")]
# Con indicativo: el enlace de WhatsApp no abre sin él. Se guarda sin espacios. Se limpia después de
# validar: con un `BeforeValidator` el contrato tendría un esquema para enviar y otro para recibir.
Whatsapp = Annotated[
    str,
    StringConstraints(pattern=r"^[ ()-]*\+[ ()-]*[1-9](?:[ ()-]*[0-9]){7,14}[ ()-]*$"),
    AfterValidator(lambda v: re.sub(r"[ ()-]", "", v)),
]
LogoId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
Correo = Annotated[str, StringConstraints(strip_whitespace=True, max_length=254, pattern=r"^[^@\s<>\"']+@[^@\s<>\"']+\.[a-zA-Z]{2,}$")]
Usuario = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9._]{1,50}$")]


class _Cerrado(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ------------------------------------------------------------------ marca y tema
class MarcaTienda(_Cerrado):
    """La identidad visible. La voz de marca no se repite aquí: vive en los ajustes del asistente."""

    nombre: Annotated[str, _limpio(1, 60), AfterValidator(_texto_seguro), AfterValidator(_una_linea)]
    eslogan: Linea | None = None
    logo: LogoId | None = Field(default=None, description="El `logo` que devuelve `POST …/tienda/logo`.")


class ColoresTienda(_Cerrado):
    fondo: Color = "#ffffff"
    superficie: Color = Field(default="#f5f5f5", description="Fondo de tarjetas y secciones alternas.")
    texto: Color = "#1a1a1a"
    primario: Color = Field(default="#1f3a8a", description="Fondo de los botones principales.")
    texto_primario: Color = Field(default="#ffffff", description="Texto sobre el color primario.")
    acento: Color = Field(default="#1f3a8a", description="Enlaces y precios.")


Tipografia = Literal["sistema", "inter", "lora", "montserrat", "nunito", "playfair", "poppins", "roboto"]


class TemaTienda(_Cerrado):
    colores: ColoresTienda = Field(default_factory=ColoresTienda)
    tipografia_titulos: Tipografia = "sistema"
    tipografia_textos: Tipografia = "sistema"
    bordes: Literal["rectos", "suaves", "redondos"] = "suaves"


# ------------------------------------------------------------------ bloques
class BotonTienda(_Cerrado):
    """Un botón lleva a una parte de la tienda, nunca a un enlace libre."""

    texto: Etiqueta
    destino: Literal["catalogo", "contacto"] = "catalogo"


class _Bloque(_Cerrado):
    visible: bool = True


class BloqueAnuncio(_Bloque):
    tipo: Literal["anuncio"]
    texto: Linea


class BloquePortada(_Bloque):
    tipo: Literal["portada"]
    titulo: Titulo
    texto: Linea | None = None
    boton: BotonTienda | None = None
    producto_id: uuid.UUID | None = Field(default=None, description="Producto cuya foto se usa de imagen.")


class BloqueCategorias(_Bloque):
    tipo: Literal["categorias"]
    titulo: Titulo | None = None
    categoria_ids: list[uuid.UUID] = Field(default_factory=list, max_length=12, description="Vacía: todas.")


class BloqueDestacados(_Bloque):
    tipo: Literal["destacados"]
    titulo: Titulo | None = None
    producto_ids: list[uuid.UUID] = Field(min_length=1, max_length=12)


class BloqueCuadricula(_Bloque):
    tipo: Literal["cuadricula"]
    titulo: Titulo | None = None
    categoria_id: uuid.UUID | None = Field(default=None, description="Vacía: todo el catálogo.")
    columnas: Literal[2, 3, 4] = 3


class BloqueTextoImagen(_Bloque):
    tipo: Literal["texto_imagen"]
    titulo: Titulo | None = None
    texto: Parrafo
    producto_id: uuid.UUID | None = Field(default=None, description="Producto cuya foto se usa de imagen.")
    imagen_a_la: Literal["izquierda", "derecha"] = "derecha"


class PreguntaTienda(_Cerrado):
    pregunta: Linea
    respuesta: Parrafo


class BloquePreguntas(_Bloque):
    tipo: Literal["preguntas"]
    titulo: Titulo | None = None
    preguntas: list[PreguntaTienda] = Field(min_length=1, max_length=20)


class BloqueContacto(_Bloque):
    tipo: Literal["contacto"]
    titulo: Titulo | None = None
    direccion: Linea | None = None
    horario: Linea | None = None
    telefono: Telefono | None = None
    whatsapp: Whatsapp | None = Field(default=None, description="Con indicativo, por ejemplo `+573001234567`.")
    correo: Correo | None = None
    instagram: Usuario | None = Field(default=None, description="Usuario, sin @ ni enlace.")
    facebook: Usuario | None = Field(default=None, description="Usuario, sin @ ni enlace.")
    tiktok: Usuario | None = Field(default=None, description="Usuario, sin @ ni enlace.")


class BloquePie(_Bloque):
    tipo: Literal["pie"]
    texto: Linea | None = None


BloqueTienda = Annotated[
    BloqueAnuncio
    | BloquePortada
    | BloqueCategorias
    | BloqueDestacados
    | BloqueCuadricula
    | BloqueTextoImagen
    | BloquePreguntas
    | BloqueContacto
    | BloquePie,
    Field(discriminator="tipo"),
]
# Bloques que solo tienen sentido una vez por página.
UNICOS = ("anuncio", "portada", "contacto", "pie")
MAX_BLOQUES = 20


def _tipos_de_bloque() -> frozenset[str]:
    union = get_args(BloqueTienda)[0]
    return frozenset(get_args(modelo.model_fields["tipo"].annotation)[0] for modelo in get_args(union))


TIPOS_DE_BLOQUE = _tipos_de_bloque()


def para_guardar(config: ConfigTienda) -> dict[str, Any]:
    """El JSON que va a la base, sin los campos vacíos: un campo nuevo solo aparece cuando alguien lo usa."""
    return config.model_dump(mode="json", exclude_none=True)


def _sin_repetir(bloques: list[Any]) -> list[Any]:
    tipos = [b.tipo for b in bloques]
    repetidos = sorted({t for t in UNICOS if tipos.count(t) > 1})
    if repetidos:
        raise ValueError(f"Solo puede haber un bloque de: {', '.join(repetidos)}.")
    return bloques


# ------------------------------------------------------------------ reglas y textos generales
class CatalogoTienda(_Cerrado):
    mostrar_agotados: bool = True
    mensaje_vacio: Linea | None = Field(default=None, description="Lo que se lee cuando no hay productos.")
    orden: Literal["recientes", "nombre", "precio_asc", "precio_desc"] = "recientes"


class PoliticasTienda(_Cerrado):
    envios: TextoLargo | None = None
    cambios: TextoLargo | None = None
    datos_personales: TextoLargo | None = None


class BuscadoresTienda(_Cerrado):
    titulo: Annotated[str, _limpio(1, 60), AfterValidator(_texto_seguro), AfterValidator(_una_linea)] | None = None
    descripcion: Linea | None = None


class AsistenteTienda(_Cerrado):
    """El botón que abre el chat web del negocio. Solo se muestra si ese chat está encendido."""

    activo: bool = Field(
        default=False,
        description="Al publicar, el chat web queda abierto a los visitantes de la tienda.",
    )
    etiqueta: Etiqueta | None = Field(default=None, description="Texto del botón.")
    color: Color | None = Field(default=None, description="Fondo del botón. Vacío: el primario del tema.")


class CompraTienda(_Cerrado):
    entregas: list[Literal["domicilio", "recoger_en_tienda"]] = Field(
        default_factory=lambda: ["domicilio", "recoger_en_tienda"],
        min_length=1,
        max_length=2,
        description="Formas de entrega que se ofrecen al comprar.",
    )


class ConfigTienda(_Cerrado):
    """La configuración completa de una tienda."""

    schema_version: Literal[1] = 1
    marca: MarcaTienda
    tema: TemaTienda = Field(default_factory=TemaTienda)
    bloques: Annotated[
        list[BloqueTienda], Field(min_length=1, max_length=MAX_BLOQUES), AfterValidator(_sin_repetir)
    ]
    catalogo: CatalogoTienda = Field(default_factory=CatalogoTienda)
    politicas: PoliticasTienda = Field(default_factory=PoliticasTienda)
    buscadores: BuscadoresTienda = Field(default_factory=BuscadoresTienda)
    asistente: AsistenteTienda | None = None
    compra: CompraTienda | None = None


# ------------------------------------------------------------------ contraste
class ColorPropuesto(BaseModel):
    campo: str
    actual: str
    propuesto: str | None


def revisar_contraste(config: ConfigTienda) -> list[ColorPropuesto]:
    """Los colores de texto por debajo de WCAG AA, cada uno con un color cercano que sí cumple."""
    c = config.tema.colores
    pares = {
        "texto": (c.texto, (c.fondo, c.superficie)),
        "acento": (c.acento, (c.fondo, c.superficie)),
        "texto_primario": (c.texto_primario, (c.primario,)),
    }
    return [
        ColorPropuesto(campo=f"tema.colores.{campo}", actual=color, propuesto=color_cercano(color, fondos))
        for campo, (color, fondos) in pares.items()
        if not cumple(color, fondos)
    ]


# ------------------------------------------------------------------ lectura de lo guardado
# `{n: función}` lleva una configuración de la versión `n` a la `n + 1`. Vacío mientras solo exista la 1.
MIGRACIONES: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {}


def _sin(datos: Any, camino: tuple[int | str, ...]) -> None:
    """Quita de `datos` el campo de `camino`. Tras el índice de un bloque, Pydantic intercala su tipo: se salta."""
    en_bloque = False
    for paso in camino[:-1]:
        if isinstance(datos, list) and isinstance(paso, int):
            datos, en_bloque = datos[paso], True
            continue
        es_tipo, en_bloque = en_bloque and isinstance(datos, dict) and datos.get("tipo") == paso, False
        if es_tipo:  # `preguntas` es a la vez un tipo de bloque y un campo suyo
            continue
        if isinstance(datos, dict) and paso in datos:
            datos = datos[paso]
    if isinstance(datos, dict):
        datos.pop(camino[-1], None)


def leer(config: Mapping[str, Any], schema_version: int) -> ConfigTienda:
    """Una configuración guardada, en el esquema vigente. Omite los bloques y los campos que no conoce."""
    datos = copy.deepcopy(dict(config))
    for version in range(schema_version, ESQUEMA_VIGENTE):
        datos = MIGRACIONES[version](datos)
    datos["schema_version"] = ESQUEMA_VIGENTE
    datos["bloques"] = [b for b in datos.get("bloques") or [] if b.get("tipo") in TIPOS_DE_BLOQUE]
    try:
        return ConfigTienda.model_validate(datos)
    except ValidationError as exc:
        for error in exc.errors():
            if error["type"] == "extra_forbidden":
                _sin(datos, error["loc"])
        return ConfigTienda.model_validate(datos)
