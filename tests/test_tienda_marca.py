"""HU-TDA-16 · sacar la marca de las páginas de un manual: lo que se busca, lo que se comprueba y lo que se descarta."""

from __future__ import annotations

import io
import json

import pytest
from pack_commerce.tienda import marca
from pack_commerce.tienda.composicion import (
    Contexto,
    RespuestaIA,
    RespuestasTienda,
    componer,
    entrada,
)
from pack_commerce.tienda.marca import PaginaTexto, RespuestaHoja, RespuestaTexto
from PIL import Image
from pydantic import ValidationError


def _p(numero: int, texto: str) -> PaginaTexto:
    return PaginaTexto(numero=numero, texto=texto)


def _colores(texto: str) -> list[str]:
    return [c.color for c in marca.colores_escritos([_p(1, texto)])]


@pytest.mark.parametrize(
    ("texto", "esperado"),
    [
        ("Principal #7A3E1D", ["#7a3e1d"]),
        ("# 7A3E1D", ["#7a3e1d"]),
        ("HEX: 102030", ["#102030"]),
        ("E0A030", ["#e0a030"]),
        ("#FA0", ["#ffaa00"]),
        ("RGB 122 62 29", ["#7a3e1d"]),
        ("rgb(122, 62, 29)", ["#7a3e1d"]),
        ("R: 122 G: 62 B: 29", ["#7a3e1d"]),
        ("RGB 300 62 29", []),
        ("facade decade", []),
        ("Cuesta 150000 pesos, artículo #123", []),
        ("C0 M100 Y100 K0", ["#ff0000"]),
        ("CMYK 0/100/100/0", ["#ff0000"]),
        ("#7A3E1D CMYK 35 75 95 40", ["#7a3e1d"]),  # el mismo color en dos sistemas no son dos colores
    ],
)
def test_colores_escritos(texto: str, esperado: list[str]) -> None:
    assert _colores(texto) == esperado


def test_el_cmyk_queda_por_revisar_y_un_valor_exacto_lo_reemplaza() -> None:
    [c] = marca.colores_escritos([_p(3, "C0 M100 Y100 K0")])
    assert (c.color, c.pagina, c.revisar) == ("#ff0000", 3, True)
    [c] = marca.colores_escritos([_p(3, "C0 M100 Y100 K0"), _p(5, "#FF0000")])
    assert (c.pagina, c.revisar) == (5, False)


PAGINAS = [
    _p(2, "Colores\nPrincipal #7A3E1D\nAcento #E0A030"),
    _p(4, "Tipografía\nTítulos: Play- fair Display Bold\nTextos: Gotham Book"),
    _p(6, "Tono de voz\nHablamos cercano y sin tecnicismos, como en la barra."),
    _p(8, "Logotipo principal"),
]
BUENA = {
    "colores": ["c2", "c1", "c9", "c2"],
    "letra_titulos": {"nombre": "Playfair Display Bold", "pagina": 4, "parecida": "lora"},
    "letra_textos": {"nombre": "Gotham", "pagina": 4, "parecida": "montserrat"},
    "tono": {"texto": "Cercano y sencillo.", "cita": "Hablamos cercano y sin tecnicismos", "pagina": 6},
    "logo_pagina": 8,
}


def _de_texto(**cambios) -> marca.MarcaLeida:
    return marca.de_texto(RespuestaTexto.model_validate({**BUENA, **cambios}), PAGINAS)


def test_cada_dato_trae_su_pagina() -> None:
    m = _de_texto()
    assert [(c.color, c.pagina, c.revisar) for c in m.colores] == [("#e0a030", 2, False), ("#7a3e1d", 2, False)]
    assert m.letra_titulos and (m.letra_titulos.tipografia, m.letra_titulos.es_la_misma, m.letra_titulos.revisar) == ("playfair", True, False)
    assert m.letra_textos and (m.letra_textos.pedida, m.letra_textos.tipografia, m.letra_textos.revisar) == ("Gotham", "montserrat", True)
    assert m.tono and (m.tono.pagina, m.tono.revisar) == (6, False)
    assert m.logo_pagina == 8


@pytest.mark.parametrize(
    ("campo", "valor"),
    [
        ("letra_titulos", {"nombre": "Futura", "pagina": 4, "parecida": "poppins"}),
        ("letra_titulos", {"nombre": "Gotham", "pagina": 2, "parecida": "poppins"}),
        ("letra_titulos", {"nombre": "Gotham", "pagina": 99, "parecida": "poppins"}),
        ("tono", {"texto": "Agresivo.", "cita": "Hablamos fuerte y claro siempre", "pagina": 6}),
        ("tono", {"texto": "Cercano.", "cita": "cercano", "pagina": 6}),
        ("tono", {"texto": "Mira <b>esto</b>", "cita": "Hablamos cercano y sin tecnicismos", "pagina": 6}),
        ("logo_pagina", 4),
        ("logo_pagina", 99),
        ("logo_pagina", "otra"),
    ],
)
def test_lo_que_no_esta_en_su_pagina_se_descarta(campo: str, valor: object) -> None:
    assert getattr(_de_texto(**{campo: valor}), campo) is None


def test_sin_colores_elegidos_se_muestran_los_escritos_por_revisar() -> None:
    m = _de_texto(colores=["#123456", "rojo"])
    assert [(c.color, c.revisar) for c in m.colores] == [("#7a3e1d", True), ("#e0a030", True)]


@pytest.mark.parametrize(("nombre", "misma"), [("Roboto Slab", False), ("Roboto Medium", True), ("Nunito Sans", False), ("Inter", True)])
def test_una_letra_de_la_misma_familia_no_es_la_misma(nombre: str, misma: bool) -> None:
    ia = RespuestaTexto.model_validate({"letra_titulos": {"nombre": nombre, "pagina": 1}})
    letra = marca.de_texto(ia, [_p(1, nombre)]).letra_titulos
    assert letra and letra.es_la_misma is misma and letra.revisar is not misma
    assert letra.tipografia == nombre.split()[0].lower()


def test_una_respuesta_con_otra_forma_no_tumba_la_lectura() -> None:
    ia = RespuestaTexto.model_validate({"colores": None, "letra_titulos": "Lora", "tono": [], "logo_pagina": {"x": 1}})
    assert marca.de_texto(ia, [_p(1, "nada")]) == marca.MarcaLeida()
    assert RespuestaHoja.model_validate({"colores": ["#fff", {"color": 3, "pagina": "x"}]}).colores[0].color is None


def test_la_ia_recibe_el_texto_como_dato_y_con_tope() -> None:
    paginas = [_p(n, "x" * 5_000) for n in range(1, 21)]
    datos = json.loads(marca.entrada_texto(paginas))
    assert sum(map(len, datos["paginas"].values())) == marca.MAX_TEXTO_IA and list(datos["paginas"])[-1] == "20"
    assert json.loads(marca.entrada_hoja([3, 7]))["paginas"] == {"3": "arriba a la izquierda", "7": "arriba a la derecha"}


# ------------------------------------------------------------------ imágenes
def hoja(*colores: str, lado: int = 800) -> bytes:
    """Una hoja con una franja de cada color en su casilla, sobre blanco."""
    imagen = Image.new("RGB", (lado, lado), "white")
    for i, color in enumerate(colores):
        x, y = (i % 2) * lado // 2, (i // 2) * lado // 2
        imagen.paste(color, (x + 40, y + 40, x + 200, y + 200))
    salida = io.BytesIO()
    imagen.save(salida, "JPEG", quality=90, comment=b"secreto")
    return salida.getvalue()


def test_un_color_de_imagen_sale_del_pixel_y_queda_por_revisar() -> None:
    ia = RespuestaHoja.model_validate(
        {
            "colores": [
                {"color": "#e0a533", "pagina": 5},
                {"color": "#803a20", "pagina": 2, "principal": True},
                {"color": "#0000ff", "pagina": 2},  # no está
                {"color": "#7a3e1d", "pagina": 5},  # está, pero en otra página
                {"color": "azul", "pagina": 2},
            ],
            "tono": {"texto": "Cercano.", "cita": "hablamos de tú siempre", "pagina": 5},
            "logo_pagina": 2,
        }
    )
    m, principales = marca.de_hoja(ia, hoja("#7a3e1d", "#e0a030"), [2, 5])
    assert [c.pagina for c in m.colores] == [5, 2] and all(c.revisar for c in m.colores)
    for leido, real in zip(m.colores, ("#e0a030", "#7a3e1d"), strict=True):
        assert marca._distancia(marca._rgb(leido.color), marca._rgb(real)) <= 3
    assert principales == [m.colores[1].color]
    assert m.tono and m.tono.revisar and m.logo_pagina == 2
    junta = marca.juntar([(m, principales), (marca.MarcaLeida(), [])], [9, 10])
    assert [c.pagina for c in junta.colores] == [2, 5] and junta.sin_leer == [9, 10]


def test_la_hoja_se_vuelve_a_guardar_sin_lo_que_no_es_imagen() -> None:
    original = hoja("#7a3e1d") + b"<script>"
    limpia = marca.limpiar_hoja(original)
    assert b"secreto" in original and b"secreto" not in limpia and b"<script>" not in limpia


@pytest.mark.parametrize("contenido", [b"", b"\xff\xd8\xff basura", b"%PDF-1.7", hoja("#000000", lado=3000), hoja("#000000", lado=40)])
def test_una_hoja_danada_enorme_o_de_otro_tipo_no_pasa(contenido: bytes) -> None:
    with pytest.raises(marca.HojaInvalida):
        marca.limpiar_hoja(contenido)


# ------------------------------------------------------------------ lo que hace con ella «Proponer con IA»
IGUALES = {"fondo": "claro", "color_principal": "c2", "letra_titulos": "poppins", "letra_textos": "poppins"}


def _contexto(**cambios) -> Contexto:
    r = {"que_vende": "Café", "estilo": "sobrio", "colores": ["#7a3e1d", "#e0a030"], **cambios}
    return Contexto(nombre="Alba", respuestas=RespuestasTienda.model_validate(r))


def test_las_dos_propuestas_respetan_la_marca_confirmada() -> None:
    c = _contexto(letra_titulos="playfair", letra_textos="lora", principal_fijo=True, tono="Cercano.")
    a, b = componer(RespuestaIA.model_validate({"direcciones": [IGUALES, IGUALES]}), c)
    for p in (a, b):
        assert (p.tema.tipografia_titulos, p.tema.tipografia_textos) == ("playfair", "lora")
        assert p.tema.colores.primario == "#7a3e1d"
    assert a.tema.colores.fondo != b.tema.colores.fondo  # y aun así se distinguen
    datos = json.loads(entrada(c))
    assert datos["negocio"]["tono"] == "Cercano."
    assert datos["ya_decidido"] == {"letra_titulos": "playfair", "letra_textos": "lora", "color_principal": "c1"}


def test_un_principal_muy_claro_se_usa_donde_se_ve() -> None:
    c = _contexto(colores=["#ffeb3b", "#7a3e1d"], principal_fijo=True)
    partes = componer(RespuestaIA.model_validate({"direcciones": [IGUALES, IGUALES]}), c)
    assert "#ffeb3b" in {p.tema.colores.primario for p in partes}
    assert len({p.tema.colores.fondo for p in partes}) == 2


def test_sin_manual_las_propuestas_siguen_como_antes() -> None:
    a, b = componer(RespuestaIA.model_validate({"direcciones": [IGUALES, IGUALES]}), _contexto())
    assert a.tema.tipografia_titulos == "poppins"
    assert a.tema.colores.primario != b.tema.colores.primario


@pytest.mark.parametrize("malo", [{"tono": "x" * 301}, {"tono": "<b>x</b>"}, {"letra_titulos": "gotham"}, {"letra_titulos": "sistema"}])
def test_la_marca_confirmada_tiene_opciones_cerradas(malo: dict) -> None:
    with pytest.raises(ValidationError):
        marca.MarcaConfirmada.model_validate(malo)
    with pytest.raises(ValidationError):
        _contexto(**malo)
