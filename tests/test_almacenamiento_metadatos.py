"""Una imagen que se publica sale sin GPS ni datos de cámara, y se ve igual."""

from __future__ import annotations

import io
import time

import pytest

from core.almacenamiento.metadatos import sin_metadatos

Image = pytest.importorskip("PIL.Image")


def _foto(formato: str, **extra: object) -> bytes:
    img = Image.effect_noise((64, 32), 90).convert("RGB")
    exif = Image.Exif()
    exif[0x010F] = "MarcaDeCamara"
    exif[0x0112] = 6
    exif.get_ifd(0x8825)[29] = "2026:12:22"
    salida = io.BytesIO()
    img.save(salida, formato, exif=exif, **extra)
    return salida.getvalue()


@pytest.mark.parametrize(
    ("formato", "extra"), [("JPEG", {}), ("JPEG", {"progressive": True}), ("PNG", {}), ("WEBP", {"lossless": True})]
)
def test_sin_metadatos_y_mismos_pixeles(formato: str, extra: dict[str, object]) -> None:
    sucia = _foto(formato, **extra)
    assert b"MarcaDeCamara" in sucia
    limpia = sin_metadatos(sucia)
    assert b"MarcaDeCamara" not in limpia and b"2026:12:22" not in limpia
    a, b = Image.open(io.BytesIO(sucia)), Image.open(io.BytesIO(limpia))
    assert a.tobytes() == b.tobytes()
    if formato == "JPEG":  # sin la orientación, la foto de un celular saldría girada
        assert dict(b.getexif()) == {0x0112: 6}


def test_quita_la_segunda_foto_que_va_despues_del_final() -> None:
    una = _foto("JPEG")
    assert sin_metadatos(una + una) == sin_metadatos(una)


def test_quita_lo_desconocido_y_conserva_el_color() -> None:
    def seg(m: int, cuerpo: bytes) -> bytes:
        return bytes([0xFF, m]) + (len(cuerpo) + 2).to_bytes(2, "big") + cuerpo

    foto = _foto("JPEG")
    icc = seg(0xE2, b"ICC_PROFILE\x00\x01\x01perfil")
    sucia = foto[:2] + seg(0xEB, b"autor-c2pa") + seg(0xE2, b"MPF\x00otra") + icc + b"\xff" * 50 + foto[2:]
    limpia = sin_metadatos(sucia)
    assert b"autor-c2pa" not in limpia and b"MPF" not in limpia and icc in limpia


@pytest.mark.parametrize(
    "bomba", [b"\xff\xd8" + b"\xff" * 5_000_000, b"RIFF\xff\xff\xff\x00WEBP" + b"XXXX\x00\x00\x00\x00" * 600_000]
)
def test_un_archivo_hecho_para_gastar_cpu_se_corta(bomba: bytes) -> None:
    inicio = time.perf_counter()
    with pytest.raises(ValueError):
        sin_metadatos(bomba)
    assert time.perf_counter() - inicio < 1


@pytest.mark.parametrize("rota", [b"\xff\xd8basura", b"\x89PNG\r\n\x1a\n\x00\x00\xff\xffIHDR", b"RIFF\x04\x00\x00\x00WEBP"])
def test_una_imagen_rota_no_se_entrega(rota: bytes) -> None:
    with pytest.raises(ValueError):
        sin_metadatos(rota)


def test_un_gif_pasa_igual() -> None:
    assert sin_metadatos(b"GIF89a...") == b"GIF89a..."
