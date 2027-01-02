"""Perfiles de archivo del controlador único de almacenamiento (ADR-0085 enmendado).

Cada `kind` declara lo que se puede subir: tipos MIME admitidos, tamaño máximo, carpeta bajo
`TENANTS_ROOT` y si el archivo es de un negocio o de la plataforma. La validación de verdad
(magic bytes) vive aquí y no en cada feature: QA, conocimiento, productos y media comparten
el mismo contrato.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass

MB = 1024 * 1024

MIME_JPEG = "image/jpeg"
MIME_PNG = "image/png"
MIME_WEBP = "image/webp"
MIME_GIF = "image/gif"
MIME_PDF = "application/pdf"
MIME_XML = "application/xml"
MIME_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MIME_TXT = "text/plain"
MIME_MD = "text/markdown"
MIME_MP3 = "audio/mpeg"
MIME_OGG = "audio/ogg"
MIME_WAV = "audio/wav"
MIME_M4A = "audio/mp4"
MIME_MP4 = "video/mp4"
MIME_3GPP = "video/3gpp"

_IMAGENES = frozenset({MIME_JPEG, MIME_PNG, MIME_WEBP, MIME_GIF})
_DOCUMENTOS = frozenset({MIME_PDF, MIME_DOCX, MIME_TXT, MIME_MD})
_AUDIO = frozenset({MIME_MP3, MIME_OGG, MIME_WAV, MIME_M4A})
_VIDEO = frozenset({MIME_MP4, MIME_3GPP})

_EXTENSION = {
    MIME_JPEG: ".jpg",
    MIME_PNG: ".png",
    MIME_WEBP: ".webp",
    MIME_GIF: ".gif",
    MIME_PDF: ".pdf",
    MIME_DOCX: ".docx",
    MIME_XML: ".xml",
    MIME_TXT: ".txt",
    MIME_MD: ".md",
    MIME_MP3: ".mp3",
    MIME_OGG: ".ogg",
    MIME_WAV: ".wav",
    MIME_M4A: ".m4a",
    MIME_MP4: ".mp4",
    MIME_3GPP: ".3gp",
}

_POR_EXTENSION = {
    ".jpg": MIME_JPEG,
    ".jpeg": MIME_JPEG,
    ".png": MIME_PNG,
    ".webp": MIME_WEBP,
    ".gif": MIME_GIF,
    ".pdf": MIME_PDF,
    ".docx": MIME_DOCX,
    ".xml": MIME_XML,
    ".txt": MIME_TXT,
    ".md": MIME_MD,
    ".markdown": MIME_MD,
    ".mp3": MIME_MP3,
    ".ogg": MIME_OGG,
    ".wav": MIME_WAV,
    ".m4a": MIME_M4A,
    ".mp4": MIME_MP4,
    ".3gp": MIME_3GPP,
}

_GENERICOS = {"", "application/octet-stream", "binary/octet-stream"}


class StorageInvalido(ValueError):
    """Archivo rechazado. `codigo` va al error de la API; el mensaje es para el dueño."""

    def __init__(self, codigo: str, mensaje: str) -> None:
        self.codigo = codigo
        super().__init__(mensaje)


@dataclass(frozen=True)
class Perfil:
    kind: str
    carpeta: str
    mimes: frozenset[str]
    max_bytes: int
    tenant_scoped: bool = True
    retencion_dias: int | None = None
    # Guarda además versiones livianas de cada foto (adenda 2026-12-23 del ADR-0085, `versiones.py`).
    versiones: bool = False


# La carpeta es relativa a `TENANTS_ROOT/<slug>/` (o a `TENANTS_ROOT/` si no es por negocio).
# `qa` mantiene la ruta histórica `.plataforma/pruebas/<run_id>/` para no mover evidencias.
PERFILES: dict[str, Perfil] = {
    "producto": Perfil("producto", "productos", _IMAGENES, 5 * MB, versiones=True),
    "avatar": Perfil("avatar", "avatares", _IMAGENES, 2 * MB, tenant_scoped=False),
    "avatar_cliente": Perfil("avatar_cliente", "avatares-clientes", _IMAGENES, 2 * MB),
    "conocimiento": Perfil("conocimiento", "conocimiento", _DOCUMENTOS, 20 * MB),
    "qa": Perfil("qa", ".plataforma/pruebas", _IMAGENES | {MIME_PDF}, 5 * MB, tenant_scoped=False),
    "media": Perfil("media", "media", _IMAGENES | _AUDIO | _VIDEO | {MIME_PDF}, 25 * MB),
    "comprobante": Perfil("comprobante", "comprobantes", _IMAGENES | {MIME_PDF}, 10 * MB),
    # Evidencia de los reportes de clientes (ADR-0213 §5): `<slug>/feedback/<report_id>/`. El máximo de 5 por envío
    # y 25 MB en total lo valida `core/feedback`.
    "feedback": Perfil("feedback", "feedback", _IMAGENES | {MIME_PDF}, 8 * MB),
    # PDF y XML de las facturas (ADR-0221 §15): documento legal, sin retención automática (la retención legal es
    # política, hoy nadie aplica `retencion_dias`). El nombre físico lo pone el servidor y no lleva número ni cliente.
    "factura": Perfil("factura", "facturas", frozenset({MIME_PDF, MIME_XML}), 5 * MB),
    # Fotos de un inmueble y de una captación (ADR-0156 §10, HU-INMO-11): `<slug>/inmuebles/<id>/` y
    # `<slug>/captaciones/<id>/`. Los borra la purga del negocio con el resto de su carpeta.
    "inmueble": Perfil("inmueble", "inmuebles", _IMAGENES, 8 * MB),
    "captacion": Perfil("captacion", "captaciones", _IMAGENES, 8 * MB),
    # QR de una cuenta de transferencia (SPEC-59): `<slug>/qr-pago/<tipo_id>.<ext>`. Se envía al cliente con los datos de la
    # cuenta; el nombre físico es el id del tipo, así que subir otro lo pisa (misma extensión) o lo reemplaza el servicio.
    "qr_pago": Perfil("qr_pago", "qr-pago", frozenset({MIME_PNG, MIME_JPEG, MIME_WEBP}), 2 * MB),
    # Logos de la tienda (HU-TDA-03, ADR-0235): público. El manual de marca va en otro perfil, que no lo es.
    "marca": Perfil("marca", "marca", frozenset({MIME_PNG, MIME_JPEG, MIME_WEBP}), 2 * MB),
    # Páginas de un manual de marca escaneado, mientras la IA las lee (HU-TDA-16, ADR-0235): `<slug>/manual-marca/<id>/`.
    # Sin ruta pública y sin firmar. Se borran al terminar; lo que quede lo quita un barrido en menos de una hora.
    "manual_marca": Perfil("manual_marca", "manual-marca", frozenset({MIME_JPEG}), 2 * MB),
}


def tipo_de(nombre: str) -> str | None:
    """Tipo del archivo por su extensión. Tabla propia: `mimetypes` depende del sistema y no siempre conoce `.webp`."""
    return _POR_EXTENSION.get("." + nombre.rsplit(".", 1)[-1].lower())


def carpetas_globales() -> frozenset[str]:
    """Carpetas de primer nivel de `TENANTS_ROOT` que son de la plataforma, no de un negocio.

    Salen de los perfiles con `tenant_scoped=False`: un perfil global nuevo queda reservado solo."""
    return frozenset(p.carpeta.split("/", 1)[0] for p in PERFILES.values() if not p.tenant_scoped)


def carpetas_del_negocio() -> list[str]:
    """Carpetas que los perfiles por negocio crean dentro de `TENANTS_ROOT/<slug>/`, en orden."""
    return sorted({p.carpeta.split("/", 1)[0] for p in PERFILES.values() if p.tenant_scoped})


def perfil(kind: str) -> Perfil:
    encontrado = PERFILES.get(kind)
    if encontrado is None:
        raise StorageInvalido("tipo_desconocido", f"Tipo de archivo desconocido: {kind}.")
    return encontrado


def _normalizado(mime: str | None) -> str:
    return (mime or "").split(";")[0].strip().lower()


def _es_docx(contenido: bytes) -> bool:
    if not contenido.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(contenido)) as archivo:
            return "word/document.xml" in archivo.namelist()
    except zipfile.BadZipFile:
        return False


def _es_xml(contenido: bytes) -> bool:
    """XML bien formado y sin DTD ni entidades: lo que lleva una declaración no se acepta ni se podría leer sin riesgo.

    Se usa `expat` de la biblioteca estándar con manejadores que cortan en cuanto aparece un `<!DOCTYPE` o un `<!ENTITY`
    (expat no descarga entidades externas por su cuenta)."""
    if not contenido.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
        return False
    from xml.parsers import expat

    def _prohibido(*_args: object) -> None:
        raise ValueError("DTD o entidad")

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _prohibido
    parser.EntityDeclHandler = _prohibido
    parser.ExternalEntityRefHandler = _prohibido
    try:
        parser.Parse(contenido, True)
    except (expat.ExpatError, ValueError):
        return False
    return True


def _es_texto(contenido: bytes) -> bool:
    muestra = contenido[:65536]
    if b"\x00" in muestra:
        return False
    try:
        muestra.decode("utf-8")
        return True
    except UnicodeDecodeError:
        try:
            muestra.decode("latin-1")
        except UnicodeDecodeError:
            return False
        imprimibles = sum(1 for b in muestra if b >= 32 or b in (9, 10, 13))
        return imprimibles / max(1, len(muestra)) > 0.95


def _firma_coincide(tipo: str, contenido: bytes) -> bool:
    """Los primeros bytes confirman el tipo declarado (no se confía solo en el navegador)."""
    if tipo == MIME_JPEG:
        return contenido.startswith(b"\xff\xd8\xff")
    if tipo == MIME_PNG:
        return contenido.startswith(b"\x89PNG\r\n\x1a\n")
    if tipo == MIME_WEBP:
        return contenido[:4] == b"RIFF" and contenido[8:12] == b"WEBP"
    if tipo == MIME_GIF:
        return contenido[:6] in (b"GIF87a", b"GIF89a")
    if tipo == MIME_PDF:
        return contenido.startswith(b"%PDF-")
    if tipo == MIME_DOCX:
        return _es_docx(contenido)
    if tipo == MIME_XML:
        return _es_xml(contenido)
    if tipo in (MIME_TXT, MIME_MD):
        return _es_texto(contenido)
    if tipo in (MIME_MP3, MIME_OGG, MIME_WAV, MIME_M4A, MIME_MP4, MIME_3GPP):
        # Audio/video: el contenedor no tiene una firma única fiable; se acepta el MIME.
        return True
    return False


def resolver_tipo(perfil_: Perfil, mime: str | None, nombre: str | None) -> str:
    """MIME admitido, por el declarado o (si es genérico) por la extensión del nombre."""
    declarado = _normalizado(mime)
    if declarado in perfil_.mimes:
        return declarado
    extension = ("." + (nombre or "").rsplit(".", 1)[-1].lower()) if nombre and "." in nombre else ""
    por_extension = _POR_EXTENSION.get(extension)
    if por_extension in perfil_.mimes and (declarado in _GENERICOS or declarado.startswith("text/")):
        return por_extension
    admitidos = ", ".join(sorted(perfil_.mimes))
    raise StorageInvalido("formato", f"Tipo de archivo no admitido. Se aceptan: {admitidos}.")


def validar(perfil_: Perfil, mime: str | None, nombre: str | None, contenido: bytes) -> tuple[str, str]:
    """Valida y devuelve `(mime, extensión)`. Lanza `StorageInvalido` si no sirve."""
    if not contenido:
        raise StorageInvalido("vacio", "El archivo está vacío.")
    if len(contenido) > perfil_.max_bytes:
        limite = perfil_.max_bytes // MB
        raise StorageInvalido("muy_grande", f"El archivo supera {limite} MB.")
    tipo = resolver_tipo(perfil_, mime, nombre)
    if not _firma_coincide(tipo, contenido):
        raise StorageInvalido("formato", "El contenido no corresponde al tipo de archivo.")
    return tipo, _EXTENSION[tipo]
