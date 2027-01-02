"""Controlador único de almacenamiento (ADR-0085 enmendado, D-SPEC-04-2).

Todo archivo que sube un usuario o descarga un canal pasa por aquí: valida tipo y tamaño,
resuelve la ruta contra `TENANTS_ROOT` sin traversal, escribe de forma atómica y devuelve una
URL firmada de vida corta. El backend es filesystem hoy; S3/R2 se enchufa después detrás de la
misma interfaz.

`key` es siempre la ruta relativa a `TENANTS_ROOT` (compatible con los archivos existentes de
QA y conocimiento), nunca una ruta absoluta ni la que manda el navegador.

El registro `stored_files` (retención, cuota, auditoría y limpieza) es el paso siguiente de la
HU: aquí no hay blobs ni metadatos en la base, solo archivos y firmas.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from core.almacenamiento import firmas, versiones
from core.almacenamiento.perfiles import PERFILES, Perfil, StorageInvalido, perfil, tipo_de, validar
from core.almacenamiento.versiones import (
    LADO_GRANDE,
    LADO_MINI,
    es_version,
    tiene_sufijo_de_version,
)
from core.config import get_settings
from core.onboarding import carpeta_del_tenant, tenants_root
from core.shared.logger import get_logger

log = get_logger(__name__)

__all__ = [
    "LADO_GRANDE",
    "LADO_MINI",
    "PERFILES",
    "URL_TTL_CANAL",
    "URL_TTL_UI",
    "StorageInvalido",
    "StoredRef",
    "abrir",
    "borrar",
    "carpeta_de",
    "es_version",
    "guardar",
    "guardar_foto",
    "key_limpia",
    "rellenar_versiones",
    "resolver_avatar",
    "tiene_sufijo_de_version",
    "tipo_de",
    "url",
    "url_para_canal",
    "url_version",
]

# Vida de la URL firmada: corta para el panel/APK, más larga para que Meta descargue la imagen
# al enviar una plantilla o un mensaje.
URL_TTL_UI = 15 * 60
URL_TTL_CANAL = 60 * 60
_DIA_S = 24 * 60 * 60

_SEGMENTO = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True, slots=True)
class StoredRef:
    key: str
    mimetype: str
    bytes: int
    sha256: str
    url: str


def _base(perfil_: Perfil, tenant_slug: str | None) -> Path:
    if perfil_.tenant_scoped:
        if not tenant_slug:
            raise StorageInvalido("tenant_requerido", "Falta el negocio del archivo.")
        return carpeta_del_tenant(tenant_slug)
    return tenants_root()


def _nombre_base(valor: str | None) -> str:
    if valor is None:
        return uuid.uuid4().hex
    if not _SEGMENTO.fullmatch(valor):
        raise StorageInvalido("nombre_invalido", "El nombre del archivo no es válido.")
    return valor


def key_limpia(key: str | None) -> bool:
    """`True` si la `key` es una ruta relativa sin trucos: sin segmentos vacíos, `.` ni `..`,
    sin barras invertidas, sin NUL y sin ser absoluta. Las keys que genera `guardar` siempre
    cumplen esto; una que no lo cumple vino de fuera (o de un dato viejo) y no se sirve ni se borra."""
    if not key or "\\" in key or "\x00" in key or key.startswith("/"):
        return False
    return all(segmento not in ("", ".", "..") for segmento in key.split("/"))


def carpeta_de(kind: str, tenant_slug: str | None = None) -> str:
    """Carpeta (relativa a `TENANTS_ROOT`) donde `guardar` deja los archivos de ese `kind`.

    Es el valor para `dentro_de` de `abrir`/`borrar`: p. ej. `carpeta_de("producto", "acme")` es
    `acme/productos`. Lanza `StorageInvalido` si el perfil es por negocio y falta el slug."""
    perfil_ = perfil(kind)
    base = _base(perfil_, tenant_slug)
    return base.relative_to(tenants_root().resolve()).joinpath(perfil_.carpeta).as_posix()


def _ruta(key: str, dentro_de: str | None = None) -> Path | None:
    """Ruta absoluta de una `key`; `None` si no es limpia o escapa de `TENANTS_ROOT`.

    Con `dentro_de` (carpeta relativa a `TENANTS_ROOT`, ver `carpeta_de`) además exige que el
    destino ya resuelto quede dentro de esa carpeta: así una key de un negocio no puede llegar al
    archivo de otro con `..`, ni por un enlace simbólico."""
    if not key_limpia(key):
        return None
    raiz = tenants_root().resolve()
    base = raiz
    if dentro_de is not None:
        if not key_limpia(dentro_de):
            return None
        base = (raiz / dentro_de).resolve()
        if base == raiz or raiz not in base.parents:
            return None
    destino = (raiz / key).resolve()
    if destino == base or base not in destino.parents:
        return None
    return destino


def url(key: str, ttl_s: int = URL_TTL_UI) -> str:
    """URL firmada para descargar el archivo (absoluta, con la base pública del backend)."""
    base = (get_settings().public_base_url or "").rstrip("/")
    return f"{base}/api/v1/files/{firmas.firmar(key, ttl_s)}"


def url_version(key: str, lado: int, *, dentro_de: str, ahora: float | None = None) -> str | None:
    """URL de la versión liviana de una foto; `None` si no existe dentro de `dentro_de`.

    Vence al final del día siguiente (UTC): es la misma durante todo el día, y así el navegador la reutiliza."""
    version = versiones.key_de_version(key, lado)
    if abrir(version, dentro_de=dentro_de) is None:
        return None
    dia = int(ahora if ahora is not None else time.time()) // _DIA_S
    base = (get_settings().public_base_url or "").rstrip("/")
    return f"{base}/api/v1/files/{firmas.firmar_hasta(version, (dia + 2) * _DIA_S)}"


def url_para_canal(key: str, *, dentro_de: str) -> str | None:
    """URL de una foto para enviarla a un cliente: la copia JPEG si la original no es JPEG ni PNG.

    Si la copia falta, la de la original. `None` si la original no existe dentro de `dentro_de`."""
    if abrir(key, dentro_de=dentro_de) is None:
        return None
    if versiones.necesita_copia_canal(key):
        copia = versiones.key_de_version(key, versiones.CANAL)
        if abrir(copia, dentro_de=dentro_de) is not None:
            return url(copia, URL_TTL_CANAL)
        log.warning("foto_sin_copia_canal", foto=key)
    return url(key, URL_TTL_CANAL)


def guardar(
    kind: str,
    contenido: bytes,
    *,
    mimetype: str | None,
    tenant_slug: str | None = None,
    subcarpeta: str = "",
    nombre: str | None = None,
    nombre_base: str | None = None,
) -> StoredRef:
    """Guarda el archivo y devuelve su referencia. Lanza `StorageInvalido` si no sirve."""
    perfil_ = perfil(kind)
    tipo, extension = validar(perfil_, mimetype, nombre, contenido)
    carpeta = _base(perfil_, tenant_slug) / perfil_.carpeta
    if subcarpeta:
        if not _SEGMENTO.fullmatch(subcarpeta):
            raise StorageInvalido("subcarpeta_invalida", "La carpeta del archivo no es válida.")
        carpeta = carpeta / subcarpeta
    nombre_fisico = f"{_nombre_base(nombre_base)}{extension}"
    carpeta.mkdir(parents=True, exist_ok=True)
    destino = carpeta / nombre_fisico
    temporal = carpeta / f".{nombre_fisico}.{uuid.uuid4().hex}.tmp"  # propio: dos subidas iguales a la vez
    temporal.write_bytes(contenido)
    temporal.replace(destino)

    key = destino.relative_to(tenants_root().resolve()).as_posix()
    return StoredRef(
        key=key,
        mimetype=tipo,
        bytes=len(contenido),
        sha256=hashlib.sha256(contenido).hexdigest(),
        url=url(key),
    )


async def guardar_foto(
    kind: str,
    contenido: bytes,
    *,
    mimetype: str | None,
    tenant_slug: str | None = None,
    nombre: str | None = None,
    nombre_base: str | None = None,
) -> StoredRef:
    """`guardar` para un perfil con versiones livianas: revisa la imagen, la guarda y deja sus versiones al lado.

    Lanza `StorageInvalido` si no se puede leer o es demasiado grande; en ese caso no guarda nada. Que falle una versión
    no impide guardar la foto."""
    perfil_ = perfil(kind)
    if not perfil_.versiones:
        raise ValueError(f"El perfil {kind} no genera versiones.")
    validar(perfil_, mimetype, nombre, contenido)
    versiones.revisar(contenido)
    livianas = await versiones.crear_con_turno(contenido)

    def _guardar() -> StoredRef:
        ref = guardar(
            kind, contenido, mimetype=mimetype, tenant_slug=tenant_slug, nombre=nombre, nombre_base=nombre_base
        )
        original = abrir(ref.key)
        if original is not None:
            versiones.escribir(original, livianas)
        return ref

    return await asyncio.to_thread(_guardar)


@dataclass(frozen=True, slots=True)
class Relleno:
    fotos: int  # originales en la carpeta
    completas: int  # ya tenían lo que les toca
    creadas: int  # fotos a las que se les creó (o, simulando, se les crearía) alguna versión
    fallidas: int


def rellenar_versiones(kind: str, tenant_slug: str, *, simular: bool = False) -> Relleno:
    """Crea las versiones que faltan de las fotos ya guardadas de un negocio. Se puede repetir; no crea carpetas."""
    perfil_ = perfil(kind)
    if not perfil_.versiones:
        raise ValueError(f"El perfil {kind} no genera versiones.")
    carpeta = _base(perfil_, tenant_slug) / perfil_.carpeta
    fotos = completas = creadas = fallidas = 0
    if not carpeta.is_dir():
        return Relleno(0, 0, 0, 0)
    for original in sorted(carpeta.iterdir()):
        # Ni temporales, ni enlaces simbólicos (podrían salir de la carpeta), ni las propias versiones.
        if original.name.startswith(".") or original.is_symlink() or not original.is_file():
            continue
        if tiene_sufijo_de_version(original.name) or tipo_de(original.name) not in perfil_.mimes:
            continue
        fotos += 1
        faltan = versiones.faltantes(original)
        if not faltan:
            completas += 1
            continue
        try:
            nuevas = {lado: v for lado, v in versiones.crear(original.read_bytes()).items() if lado in faltan}
        except (OSError, MemoryError, StorageInvalido) as exc:
            log.warning("foto_relleno_fallido", tenant=tenant_slug, foto=original.name, motivo=type(exc).__name__)
            fallidas += 1
            continue
        if not nuevas:  # animación: no lleva la versión grande
            completas += 1
        elif simular or versiones.escribir(original, nuevas) == len(nuevas):
            creadas += 1
        else:
            fallidas += 1
    return Relleno(fotos, completas, creadas, fallidas)


def abrir(key: str, *, dentro_de: str | None = None) -> Path | None:
    """Ruta física de un archivo; `None` si la key no es limpia, escapa de `TENANTS_ROOT` (o de
    `dentro_de`, si se pasa) o no existe."""
    try:
        destino = _ruta(key, dentro_de)
        return destino if destino is not None and destino.is_file() else None
    except OSError:  # p. ej. un nombre más largo de lo que admite el disco
        return None


def borrar(key: str, *, dentro_de: str | None = None) -> None:
    """Borra el archivo (limpieza o reemplazo). Nunca toca algo fuera de `TENANTS_ROOT` (ni de
    `dentro_de`, si se pasa) ni una carpeta; una key hostil se ignora."""
    destino = _ruta(key, dentro_de)
    if destino is not None and destino.is_file():
        destino.unlink(missing_ok=True)
        versiones.borrar_de(destino)  # después de la original: así quien esté creando una versión la retira


def resolver_avatar(valor: object, *, dentro_de: str | None) -> str | None:
    """URL para mostrar un avatar: respeta una URL externa o firma la `key` guardada.

    Solo firma un archivo que existe dentro de `dentro_de` (la carpeta del perfil, ver `carpeta_de`); lo demás es `None`.
    El valor puede venir de fuera, así que no lanza: una foto que no sirve no tumba la lista."""
    if not isinstance(valor, str) or not valor:
        return None
    if valor.startswith(("http://", "https://")):
        return valor
    if dentro_de is None:
        return None
    try:
        existe = abrir(valor, dentro_de=dentro_de) is not None
    except (OSError, ValueError):  # p. ej. un nombre más largo de lo que admite el disco
        return None
    return url(valor) if existe else None
