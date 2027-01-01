"""HU-TDA-09 · la skill `/crear-tienda`: el manual en el equipo, la sesión y los argumentos."""

from __future__ import annotations

import importlib.util
import io
import json
import shutil
import stat
import sys
from pathlib import Path
from types import ModuleType

import httpx
import pytest

RUTA = Path(__file__).resolve().parents[1] / ".claude/skills/crear-tienda/scripts/tienda.py"
con_poppler = pytest.mark.skipif(shutil.which("pdftotext") is None, reason="requiere poppler-utils")


def cargar() -> ModuleType:
    spec = importlib.util.spec_from_file_location("skill_crear_tienda", RUTA)
    assert spec and spec.loader
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = modulo
    spec.loader.exec_module(modulo)
    return modulo


tienda = cargar()


@pytest.fixture(autouse=True)
def carpeta(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return tmp_path / "config" / "solvershub" / "tienda"


def pdf_de_texto(*paginas: str) -> bytes:
    """Un PDF mínimo con una línea de texto por renglón."""
    n = len(paginas)
    objetos = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        f"<</Type/Pages/Count {n}/Kids[{' '.join(f'{4 + 2 * i} 0 R' for i in range(n))}]>>".encode(),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    for i, texto in enumerate(paginas):
        lineas = " ".join(f"({x}) Tj 0 -20 Td" for x in texto.split("\n"))
        flujo = f"BT /F1 12 Tf 50 700 Td {lineas} ET".encode()
        objetos.append(
            f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents {5 + 2 * i} 0 R/Resources<</Font<</F1 3 0 R>>>>>>".encode()
        )
        objetos.append(b"<</Length %d>>stream\n%s\nendstream" % (len(flujo), flujo))
    salida, lugares = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objetos, 1):
        lugares.append(len(salida))
        salida += b"%d 0 obj%s\nendobj\n" % (i, o)
    inicio = len(salida)
    salida += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objetos) + 1)
    salida += b"".join(b"%010d 00000 n \n" % x for x in lugares)
    salida += b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objetos) + 1, inicio)
    return bytes(salida)


def pdf_de_imagenes(*colores: str, lado: tuple[int, int] = (600, 800)) -> bytes:
    from PIL import Image

    imagenes = [Image.new("RGB", lado, c) for c in colores]
    salida = io.BytesIO()
    imagenes[0].save(salida, "PDF", save_all=True, append_images=imagenes[1:])
    return salida.getvalue()


# ------------------------------------------------------------------ el manual
@con_poppler
def test_un_manual_con_texto_va_como_texto_y_con_su_numero_de_pagina() -> None:
    pdf = pdf_de_texto("Colores de la marca cafetera\nPrincipal #7A3E1D", "Tono de voz cercano y sin tecnicismos")
    lectura, hojas = tienda.preparar_manual(pdf, "2")
    assert hojas == [] and lectura["modo"] == "texto"
    assert lectura["paginas"] == [{"numero": 2, "texto": "Tono de voz cercano y sin tecnicismos"}]
    lectura, _ = tienda.preparar_manual(pdf)
    assert "#7A3E1D" in lectura["paginas"][0]["texto"] and "\n" in lectura["paginas"][0]["texto"]


@con_poppler
@pytest.mark.parametrize("lado", [(600, 800), (800, 600), (200, 1600)])
def test_cada_pagina_dibujada_cae_en_la_casilla_que_lee_el_servidor(lado: tuple[int, int]) -> None:
    from pack_commerce.tienda import marca

    colores = ("#7a3e1d", "#e0a030", "#102030", "#208040", "#aa2266")
    lectura, hojas = tienda.preparar_manual(pdf_de_imagenes(*colores, lado=lado))
    assert lectura["modo"] == "imagen" and [p["numero"] for p in lectura["paginas"]] == [1, 2, 3, 4, 5]
    assert len(hojas) == marca.hojas_de(5) == 2
    limpias = [marca.limpiar_hoja(h) for h in hojas]
    for i, color in enumerate(colores):
        cuentas = marca._pixeles(limpias[i // 4], range(4))
        for casilla, cuenta in cuentas.items():
            assert (marca._en_pixeles(color, cuenta) is not None) == (casilla == i % 4)


@con_poppler
def test_un_manual_con_clave_o_danado_se_dice() -> None:
    pypdf = pytest.importorskip("pypdf")
    escritor = pypdf.PdfWriter(clone_from=io.BytesIO(pdf_de_texto("hola")))
    escritor.encrypt("secreta", algorithm="RC4-128")
    cerrado = io.BytesIO()
    escritor.write(cerrado)
    with pytest.raises(tienda.Falla, match="contraseña"):
        tienda.preparar_manual(cerrado.getvalue())
    with pytest.raises(tienda.Falla, match="dañado"):
        tienda.preparar_manual(b"no soy un pdf")


def test_sin_poppler_dice_como_instalarlo(monkeypatch) -> None:
    monkeypatch.setenv("PATH", "")
    with pytest.raises(tienda.Falla, match="poppler"):
        tienda.preparar_manual(b"%PDF-1.4")


@pytest.mark.parametrize(
    ("texto", "total", "esperado"),
    [(None, 3, [1, 2, 3]), ("1-3, 5", 9, [1, 2, 3, 5]), ("5,1", 9, [1, 5]), ("2\u20133", 9, [2, 3])],
)
def test_elegir_paginas(texto: str | None, total: int, esperado: list[int]) -> None:
    assert tienda.elegir_paginas(texto, total) == esperado


@pytest.mark.parametrize(("texto", "total"), [(None, 21), ("0", 5), ("3-1", 5), ("6", 5), ("x", 5), ("1-21", 40)])
def test_paginas_que_no_se_pueden(texto: str | None, total: int) -> None:
    with pytest.raises(tienda.Falla):
        tienda.elegir_paginas(texto, total)


# ------------------------------------------------------------------ la sesión
def _sesion(ambiente: str = "test", api: str | None = None) -> Path:
    ruta = tienda._ruta_sesion(ambiente)
    tienda._guardar(ruta, {"api": api or tienda.AMBIENTES[ambiente], "token": "T0KEN-SECRETO"})
    return ruta


def test_la_sesion_solo_la_lee_su_usuario_y_no_cambia_de_ambiente(carpeta) -> None:
    ruta = _sesion()
    assert stat.S_IMODE(ruta.stat().st_mode) == 0o600 and stat.S_IMODE(carpeta.stat().st_mode) == 0o700
    assert tienda._token("test") == "T0KEN-SECRETO"
    with pytest.raises(tienda.Falla, match="No hay una sesión en produccion"):
        tienda._token("produccion")
    shutil.copy(ruta, tienda._ruta_sesion("produccion"))  # copiada a mano tampoco sirve
    with pytest.raises(tienda.Falla, match="No hay una sesión"):
        tienda._token("produccion")
    ruta.chmod(0o644)
    with pytest.raises(tienda.Falla, match="Otros usuarios"):
        tienda._token("test")


def test_entrar_no_corre_sin_una_terminal(capsys, monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("correo\nclave\n"))
    assert tienda.main(["entrar"]) == 1
    assert "en su Terminal" in capsys.readouterr().err


@pytest.mark.parametrize("respuesta", [401, 500, "caida", "html"])
async def test_ningun_error_muestra_la_sesion(respuesta) -> None:
    def contestar(pedido: httpx.Request) -> httpx.Response:
        assert pedido.headers["Authorization"] == "Bearer T0KEN-SECRETO"
        if respuesta == "caida":
            raise httpx.ConnectError(f"falló con {pedido.headers}")
        return httpx.Response(200 if respuesta == "html" else respuesta, text="<html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(contestar), base_url="http://x") as http:
        t = tienda.Tienda(http, "test", "T0KEN-SECRETO")
        with pytest.raises(tienda.Falla) as e:
            await t.negocios()
    assert "T0KEN" not in str(e.value) and e.value.__cause__ is None


async def test_salir_cierra_en_el_servidor_y_borra_el_archivo_aunque_no_haya_red() -> None:
    def caida(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("sin red")

    ruta = _sesion()
    async with httpx.AsyncClient(transport=httpx.MockTransport(caida), base_url="http://x") as http:
        r = await tienda.salir(http, "test")
    assert not ruta.exists() and r == {"sesion_borrada_del_equipo": True, "cerrada_en_el_servidor": False}


# ------------------------------------------------------------------ producción
@pytest.mark.parametrize(
    ("extra", "pasa"),
    [([], False), (["--confirmo-negocio", "cafe luna"], False), (["--confirmo-negocio", "Café Luna"], True)],
)
async def test_en_produccion_un_cambio_pide_el_nombre_exacto(extra: list[str], pasa: bool) -> None:
    pedidos = []

    def contestar(pedido: httpx.Request) -> httpx.Response:
        pedidos.append((pedido.method, pedido.url.path))
        if pedido.url.path.endswith("/tenants"):
            return httpx.Response(200, json={"items": [{"id": "1", "name": "Café Luna"}, {"id": "2", "name": "Café Luna 2"}]})
        return httpx.Response(200, json={"id": "a", "situacion": "descartado"})

    _sesion("produccion")
    a = tienda.analizador().parse_args(
        ["descartar", "9d7a1c52-52f4-4b53-9e5f-0a8a4a1f9a11", "--negocio", "café luna", "--ambiente", "produccion", *extra]
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(contestar), base_url="http://x") as http:
        if pasa:
            assert (await tienda.correr(a, http))["negocio"] == "Café Luna"
        else:
            with pytest.raises(tienda.Falla, match="PRODUCCIÓN"):
                await tienda.correr(a, http)
    assert any(m == "POST" for m, _ in pedidos) is pasa


def test_todo_paso_que_escribe_esta_marcado() -> None:
    """Un paso nuevo que cambie algo no puede quedar fuera de la confirmación de producción."""
    accion = next(x for x in tienda.analizador()._actions if x.dest == "paso")
    leen = {"entrar", "salir", "negocios", "estado", "propuestas", "vista-previa", "borrador", "ajuste", "direccion"}
    assert set(accion.choices) == leen | tienda.ESCRIBEN


# ------------------------------------------------------------------ de dónde salió cada cosa
def test_origen_no_llama_del_manual_a_lo_que_no_salio_de_ahi() -> None:
    config = {
        "marca": {"nombre": "Luna", "logo": None},
        "tema": {
            "colores": {"primario": "#7a3e1d", "fondo": "#ffffff", "acento": "#112233", "texto": "#445566"},
            "tipografia_titulos": "playfair",
            "tipografia_textos": "inter",
        },
    }
    lectura = {
        "confirmada": {"colores": ["#7a3e1d", "#112233"], "letra_titulos": "playfair", "letra_textos": "inter"},
        "encontrada": {
            "colores": [{"color": "#7a3e1d", "pagina": 2}],
            "letra_titulos": {"tipografia": "playfair", "es_la_misma": False, "pagina": 4},
            "letra_textos": {"tipografia": "roboto", "es_la_misma": True, "pagina": 4},
        },
    }
    o = tienda.origen(config, {"colores": ["#445566"]}, lectura, {"portada.titulo": "Hola"})
    assert {k: v["origen"] for k, v in o["colores"].items()} == {
        "primario": "manual, página 2", "fondo": "propuesta", "acento": "marca confirmada, corregido a mano", "texto": "respuestas",
    }  # fmt: skip
    assert o["letra_titulos"]["origen"] == "manual, página 4 (la más parecida)"
    assert o["letra_textos"]["origen"] == "marca confirmada, corregida a mano"
    assert o["textos_propuestos_por_la_ia"] == {"portada.titulo": "Hola"}
    assert tienda.origen(config, {}, None, {})["colores"]["primario"]["origen"] == "propuesta"


def test_la_memoria_no_guarda_contenido_del_negocio(carpeta) -> None:
    t = tienda.Tienda(httpx.AsyncClient(), "test", "T0KEN-SECRETO")
    t.negocio = {"id": "1", "nombre": "Luna"}
    t._recordar("claves", "abc", "clave")
    assert json.loads((carpeta / "memoria-test.json").read_text()) == {"1": {"claves": {"abc": "clave"}}}


async def test_no_pide_la_clave_si_al_otro_lado_no_esta_la_api(monkeypatch) -> None:
    def panel(pedido: httpx.Request) -> httpx.Response:
        assert pedido.method == "GET"
        return httpx.Response(404, html="<html>")

    terminal = io.StringIO()
    terminal.isatty = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr(sys, "stdin", terminal)
    monkeypatch.setattr(sys, "stderr", terminal)
    monkeypatch.setattr(tienda.getpass, "getpass", lambda _="": pytest.fail("pidió la clave"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(panel), base_url="http://x") as http:
        with pytest.raises(tienda.Falla, match="no publica la API"):
            await tienda.entrar(http, "produccion")


async def test_salir_no_manda_una_sesion_de_otro_ambiente() -> None:
    _sesion("produccion", api=tienda.AMBIENTES["test"])
    ruta = tienda._ruta_sesion("produccion")
    sin_red = httpx.MockTransport(lambda _: pytest.fail("la mandó"))
    async with httpx.AsyncClient(transport=sin_red, base_url="http://x") as http:
        assert (await tienda.salir(http, "produccion"))["cerrada_en_el_servidor"] is False
    assert not ruta.exists()


def test_respuestas_de_otro_pedido() -> None:
    usadas = {"que_vende": "Café de origen", "estilo": "natural", "colores": ["#7a3e1d"], "logo": None}
    assert tienda._mismas({"que_vende": " Café  de origen", "colores": ["#7A3E1D"]}, usadas)
    assert not tienda._mismas({"que_vende": "Postres"}, usadas) and not tienda._mismas({}, None)


def test_una_lectura_incompleta_y_un_fallo_dicen_lo_que_cuesta() -> None:
    r = tienda._lectura({"paginas": [1, 2], "encontrada": {"sin_leer": [2]}})
    assert "[2]" in r["sin_leer"] and '--paginas "1, 2"' in r["sin_leer"]
    assert "1.5 créditos" in tienda._fallo("formato", 1.5) and "0 créditos" in tienda._fallo("proveedor", None)
