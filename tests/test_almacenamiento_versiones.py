"""Versiones livianas de las fotos de producto (HU-CRM-30, adenda 2026-12-23 del ADR-0085)."""

from __future__ import annotations

import asyncio
import io
import struct
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pack_commerce.fotos import key_foto_valida, url_foto, url_foto_para_canal, urls_de_foto
from PIL import Image
from typer.testing import CliRunner

from core import almacenamiento
from core.almacenamiento import StorageInvalido, versiones

NEGOCIO, OTRO = "tienda-a", "tienda-b"
CARPETA = f"{NEGOCIO}/productos"
DIA = 24 * 60 * 60


@pytest.fixture(autouse=True)
def raiz(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from core.config import get_settings

    monkeypatch.setenv("TENANTS_ROOT", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def _imagen(ancho: int = 1600, alto: int = 1200, formato: str = "JPEG", modo: str = "RGB", **extra: object) -> bytes:
    img = Image.effect_noise((ancho // 8, alto // 8), 60).resize((ancho, alto)).convert(modo)
    salida = io.BytesIO()
    img.save(salida, formato, **extra)
    return salida.getvalue()


def _abrir(datos: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(datos))
    img.load()
    return img


async def _subir(contenido: bytes, mime: str = "image/jpeg", slug: str = NEGOCIO) -> str:
    return (await almacenamiento.guardar_foto("producto", contenido, mimetype=mime, tenant_slug=slug)).key


# ------------------------------------------------------------------ crear
def test_crea_las_dos_en_webp_y_sin_ampliar() -> None:
    v = versiones.crear(_imagen(1600, 1200))
    assert {lado: _abrir(d).size for lado, d in v.items()} == {320: (320, 240), 1080: (1080, 810)}
    assert all(_abrir(d).format == "WEBP" for d in v.values())
    chica = versiones.crear(_imagen(200, 100))
    assert {_abrir(d).size for d in chica.values()} == {(200, 100)}


def test_sin_metadatos_y_con_la_orientacion_aplicada() -> None:
    exif = Image.Exif()
    exif[0x010F] = "MarcaDeCamara"
    exif[0x0112] = 6  # girada
    exif.get_ifd(0x8825)[29] = "2026:12:22"
    for datos in versiones.crear(_imagen(800, 400, exif=exif)).values():
        img = _abrir(datos)
        assert img.height > img.width
        assert b"MarcaDeCamara" not in datos and b"EXIF" not in datos and not img.getexif()


@pytest.mark.parametrize(("formato", "modo"), [("PNG", "RGBA"), ("PNG", "LA"), ("PNG", "P"), ("PNG", "1"), ("JPEG", "CMYK")])
def test_otros_modos_de_color(formato: str, modo: str) -> None:
    v = versiones.crear(_imagen(640, 480, formato, modo))
    assert _abrir(v[320]).size == (320, 240)


def test_png_de_16_bits_no_sale_blanco() -> None:
    salida = io.BytesIO()
    Image.new("I;16", (400, 400), 0x8000).save(salida, "PNG")
    gris = _abrir(versiones.crear(salida.getvalue())[320]).convert("L").getpixel((10, 10))
    assert 118 <= gris <= 138


@pytest.mark.parametrize("formato", ["GIF", "WEBP"])
def test_una_animacion_solo_lleva_la_chica(formato: str) -> None:
    cuadros = [Image.new("RGB", (640, 480), c) for c in ("red", "blue")]
    salida = io.BytesIO()
    cuadros[0].save(salida, formato, save_all=True, append_images=cuadros[1:])
    v = versiones.crear(salida.getvalue())
    assert set(v) == {320, versiones.CANAL} and not getattr(_abrir(v[320]), "is_animated", False)
    copia = _abrir(v[versiones.CANAL])
    assert copia.format == "JPEG" and copia.size == (640, 480) and copia.getpixel((10, 10))[0] > 200  # el primer cuadro


# ------------------------------------------------------------------ copia JPEG para los canales
def test_la_copia_para_canales_solo_si_no_es_jpeg_ni_png() -> None:
    assert versiones.CANAL not in versiones.crear(_imagen()) and versiones.CANAL not in versiones.crear(_imagen(formato="PNG"))
    copia = _abrir(versiones.crear(_imagen(5000, 400, "WEBP"))[versiones.CANAL])
    assert copia.format == "JPEG" and copia.mode == "RGB" and copia.size == (1080, 86)


def test_la_copia_para_canales_sale_con_fondo_blanco_derecha_y_sin_metadatos() -> None:
    exif = Image.Exif()
    exif[0x010F] = "MarcaDeCamara"
    exif[0x0112] = 6  # girada
    salida = io.BytesIO()
    Image.new("RGBA", (800, 400), (0, 0, 0, 0)).save(salida, "WEBP", exif=exif, xmp=b"<x>autor</x>")
    datos = versiones.crear(salida.getvalue())[versiones.CANAL]
    img = _abrir(datos)
    assert img.size == (400, 800) and min(img.getpixel((50, 50))) > 250
    assert b"MarcaDeCamara" not in datos and b"autor" not in datos and not img.getexif()

    salida = io.BytesIO()
    Image.new("RGB", (64, 64), "red").save(salida, "GIF", comment=b"secreto")
    assert b"secreto" in salida.getvalue() and b"secreto" not in versiones.crear(salida.getvalue())[versiones.CANAL]


def _key(url: str | None) -> str | None:
    from core.almacenamiento import firmas

    return firmas.verificar((url or "").rsplit("/", 1)[1])


async def test_al_cliente_le_llega_la_copia_y_al_panel_la_original(raiz: Path) -> None:
    key = await _subir(_imagen(formato="WEBP"), "image/webp")
    producto = SimpleNamespace(image_key=key, image_url=None)
    assert _key(url_foto(producto, NEGOCIO)) == key
    copia = url_foto_para_canal(producto, NEGOCIO)
    assert _key(copia) == f"{key}.canal.jpg"
    r = _cliente().get("/api/v1/files/" + (copia or "").rsplit("/", 1)[1])
    assert (r.headers["content-type"], r.headers["cache-control"]) == ("image/jpeg", "private, max-age=300")

    (raiz / f"{key}.canal.jpg").unlink()  # sin la copia, la original
    assert _key(url_foto_para_canal(producto, NEGOCIO)) == key
    assert versiones.faltantes(raiz / key) == [versiones.CANAL]
    r = almacenamiento.rellenar_versiones("producto", NEGOCIO)
    assert (r.creadas, r.fallidas) == (1, 0) and _key(url_foto_para_canal(producto, NEGOCIO)) == f"{key}.canal.jpg"

    almacenamiento.borrar(key, dentro_de=CARPETA)
    assert list((raiz / CARPETA).iterdir()) == []


async def test_al_cliente_una_jpeg_o_un_link_salen_igual_y_una_ajena_no_sale(raiz: Path) -> None:
    key = await _subir(_imagen())
    assert _key(url_foto_para_canal(SimpleNamespace(image_key=key, image_url=None), NEGOCIO)) == key
    link = SimpleNamespace(image_key=None, image_url="https://cdn.ejemplo.com/a.webp")
    assert url_foto_para_canal(link, NEGOCIO) == "https://cdn.ejemplo.com/a.webp"
    ajena = SimpleNamespace(image_key=await _subir(_imagen(formato="WEBP"), "image/webp", OTRO), image_url=None)
    assert url_foto_para_canal(ajena, NEGOCIO) is None and url_foto_para_canal(ajena, None) is None
    assert almacenamiento.url_para_canal(ajena.image_key, dentro_de=CARPETA) is None


async def test_una_copia_que_enlaza_a_otro_negocio_no_se_firma(raiz: Path) -> None:
    key = await _subir(_imagen(formato="WEBP"), "image/webp")
    ajena = await _subir(_imagen(), slug=OTRO)
    copia = raiz / f"{key}.canal.jpg"
    copia.unlink()
    copia.symlink_to(raiz / ajena)
    assert _key(almacenamiento.url_para_canal(key, dentro_de=CARPETA)) == key
    almacenamiento.borrar(key, dentro_de=CARPETA)
    assert (raiz / ajena).is_file() and not copia.is_symlink()


def _png_enorme(lado: int) -> bytes:
    """Un PNG de pocos bytes que declara `lado × lado`."""

    def bloque(tipo: bytes, datos: bytes) -> bytes:
        return struct.pack(">I", len(datos)) + tipo + datos + struct.pack(">I", zlib.crc32(tipo + datos))

    cabecera = struct.pack(">IIBBBBB", lado, lado, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + bloque(b"IHDR", cabecera) + bloque(b"IDAT", zlib.compress(b"\0")) + bloque(b"IEND", b"")


@pytest.mark.parametrize("lado", [8_000, 60_000])
def test_demasiado_grande_se_rechaza_sin_descomprimir(lado: int) -> None:
    with pytest.raises(StorageInvalido) as e:
        versiones.revisar(_png_enorme(lado))
    assert e.value.codigo == "imagen_muy_grande"


# ------------------------------------------------------------------ guardar y borrar
async def test_guardar_deja_las_versiones_y_borrar_las_quita(raiz: Path) -> None:
    key = await _subir(_imagen())
    nombres = {p.name for p in (raiz / CARPETA).iterdir()}
    base = key.rsplit("/", 1)[1]
    assert nombres == {base, f"{base}.v320.webp", f"{base}.v1080.webp"}
    almacenamiento.borrar(key, dentro_de=CARPETA)
    assert list((raiz / CARPETA).iterdir()) == []


@pytest.mark.parametrize("contenido", [b"\xff\xd8\xff" + b"0" * 64, _imagen()[:5000]])
async def test_una_imagen_ilegible_no_se_guarda(raiz: Path, contenido: bytes) -> None:
    with pytest.raises(StorageInvalido) as e:
        await _subir(contenido)
    assert e.value.codigo == "imagen_ilegible"
    assert not (raiz / CARPETA).exists()


async def test_sin_turno_o_sin_memoria_la_foto_se_guarda_igual(raiz: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _sin_memoria(_c: bytes) -> dict[int, bytes]:
        raise MemoryError

    monkeypatch.setattr(versiones, "crear", _sin_memoria)
    assert (raiz / await _subir(_imagen())).is_file()

    monkeypatch.undo()
    monkeypatch.setenv("TENANTS_ROOT", str(raiz))
    ocupado = asyncio.Semaphore(0)
    monkeypatch.setattr(versiones, "_turno", ocupado)
    monkeypatch.setattr(versiones, "_ESPERA_TURNO_S", 0.01)
    key = await _subir(_imagen())
    assert (raiz / key).is_file() and versiones.faltantes(raiz / key) == [320, 1080]
    # Aun sin turno, una imagen demasiado grande se rechaza.
    with pytest.raises(StorageInvalido):
        await _subir(_png_enorme(8_000), "image/png")


async def test_el_turno_se_suelta_siempre(monkeypatch: pytest.MonkeyPatch) -> None:
    turno = asyncio.Semaphore(1)
    monkeypatch.setattr(versiones, "_turno", turno)
    await versiones.crear_con_turno(_imagen(400, 300))
    with pytest.raises(StorageInvalido):
        await versiones.crear_con_turno(b"nada")
    await asyncio.sleep(0)
    assert not turno.locked()


def test_si_la_original_se_borro_no_quedan_versiones(raiz: Path) -> None:
    (raiz / CARPETA).mkdir(parents=True)
    assert versiones.escribir(raiz / CARPETA / "foto.jpg", {320: b"x"}) == 0
    assert list((raiz / CARPETA).iterdir()) == []


# ------------------------------------------------------------------ firmar y servir
async def test_la_url_es_la_misma_todo_el_dia(raiz: Path) -> None:
    key = await _subir(_imagen())
    hoy = 20_000 * DIA
    urls = {almacenamiento.url_version(key, 320, dentro_de=CARPETA, ahora=hoy + s) for s in (0, 3600, DIA - 1)}
    assert len(urls) == 1
    manana = almacenamiento.url_version(key, 320, dentro_de=CARPETA, ahora=hoy + DIA)
    assert manana not in urls
    token = urls.pop().rsplit("/", 1)[1]
    from core.almacenamiento import firmas

    assert firmas.verificar(token, ahora=hoy + 2 * DIA - 1) == f"{key}.v320.webp"
    assert firmas.verificar(token, ahora=hoy + 2 * DIA + 1) is None


def _cliente() -> TestClient:
    from core.api.routers.files import router

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    return TestClient(app)


async def test_solo_las_versiones_se_guardan_un_dia(raiz: Path) -> None:
    producto = SimpleNamespace(image_key=await _subir(_imagen(formato="WEBP"), "image/webp"), image_url=None)
    urls = urls_de_foto(producto, NEGOCIO)
    (raiz / NEGOCIO / "media").mkdir()
    (raiz / NEGOCIO / "media" / "a.jpg.v320.webp").write_bytes(b"x")  # mismo sufijo en otra carpeta
    otra = almacenamiento.url(f"{NEGOCIO}/media/a.jpg.v320.webp")

    def ver(url: str | None) -> tuple[str, str]:
        r = _cliente().get("/api/v1/files/" + (url or "").rsplit("/", 1)[1])
        assert r.status_code == 200, r.text
        return r.headers["cache-control"], r.headers["content-type"]

    assert ver(urls.mini) == ver(urls.grande) == ("private, max-age=86400", "image/webp")
    assert ver(urls.original) == ("private, max-age=300", "image/webp")
    assert ver(otra)[0] == "private, max-age=300"


async def test_urls_solo_del_negocio_y_con_respaldo(raiz: Path) -> None:
    ajena = SimpleNamespace(image_key=await _subir(_imagen(), slug=OTRO), image_url=None)
    assert url_foto(ajena, NEGOCIO) is None and url_foto(ajena, None) is None
    assert urls_de_foto(ajena, NEGOCIO).mini is None

    key = await _subir(_imagen())
    propia = SimpleNamespace(image_key=key, image_url=None)
    versiones.borrar_de(raiz / key)
    urls = urls_de_foto(propia, NEGOCIO)
    assert urls.original and urls.mini == urls.grande == urls.original

    larga = SimpleNamespace(image_key=f"{CARPETA}/{'a' * 300}.jpg", image_url=None)
    assert url_foto(larga, NEGOCIO) is None

    externa = SimpleNamespace(image_key=None, image_url="https://cdn.ejemplo.com/a.jpg")
    assert urls_de_foto(externa, NEGOCIO).mini == "https://cdn.ejemplo.com/a.jpg"


def test_el_nombre_de_una_version_es_reservado() -> None:
    assert key_foto_valida(f"{CARPETA}/a.jpg", NEGOCIO)
    for nombre in ("a.jpg.v320.webp", "a.jpg.v1080.webp", "a.jpg.V320.WEBP", "a.webp.canal.jpg", "a.webp.CANAL.JPG"):
        assert not key_foto_valida(f"{CARPETA}/{nombre}", NEGOCIO)


# ------------------------------------------------------------------ relleno
def _preparar_relleno(raiz: Path) -> Path:
    carpeta = raiz / CARPETA
    carpeta.mkdir(parents=True)
    (carpeta / "vieja.jpg").write_bytes(_imagen())
    (carpeta / "rota.jpg").write_bytes(b"\xff\xd8\xffnada")
    (carpeta / ".temporal.jpg").write_bytes(_imagen(100, 100))
    (raiz / "secreto.jpg").write_bytes(_imagen(100, 100))
    (carpeta / "enlace.jpg").symlink_to(raiz / "secreto.jpg")
    return carpeta


def test_relleno_simula_crea_y_se_puede_repetir(raiz: Path) -> None:
    carpeta = _preparar_relleno(raiz)
    antes = sorted(p.name for p in carpeta.iterdir())
    r = almacenamiento.rellenar_versiones("producto", NEGOCIO, simular=True)
    assert (r.fotos, r.completas, r.creadas, r.fallidas) == (2, 0, 1, 1)
    assert sorted(p.name for p in carpeta.iterdir()) == antes

    r = almacenamiento.rellenar_versiones("producto", NEGOCIO)
    assert (r.fotos, r.completas, r.creadas, r.fallidas) == (2, 0, 1, 1)
    assert set(p.name for p in carpeta.iterdir()) - set(antes) == {"vieja.jpg.v320.webp", "vieja.jpg.v1080.webp"}

    r = almacenamiento.rellenar_versiones("producto", NEGOCIO)
    assert (r.completas, r.creadas) == (1, 0)


def test_comando_de_relleno(raiz: Path) -> None:
    from cli.commands.tenant import app

    carpeta = _preparar_relleno(raiz)
    (carpeta / "rota.jpg").unlink()
    (raiz / "sin-fotos").mkdir()
    correr = CliRunner().invoke
    assert "1 por crear" in correr(app, ["fotos-livianas", "--todos"]).output
    r = correr(app, ["fotos-livianas", NEGOCIO, "--aplicar"])
    assert r.exit_code == 0 and "1 creadas" in r.output
    assert correr(app, ["fotos-livianas"]).exit_code != 0
    assert correr(app, ["fotos-livianas", "no-existe", "--aplicar"]).exit_code != 0
    assert not (raiz / "no-existe").exists() and not (raiz / "sin-fotos" / "productos").exists()
