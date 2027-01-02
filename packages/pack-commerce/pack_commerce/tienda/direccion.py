"""La dirección de cada tienda: qué nombres sirven, cómo se toman y cómo se cambian (HU-TDA-04, ADR-0235).

- **Un nombre se toma para siempre.** Queda en `storefront_reserved_names`, una tabla de sistema que la purga del
  negocio no toca: nadie hereda la dirección, los enlaces ni los códigos QR de otro.
- **Se toma al publicar**, no al guardar un borrador: un borrador sin plan no puede acaparar nombres.
- **La anterior sigue siendo de la tienda** y lleva a la vigente. Volver a ella no gasta cupo.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import func, select, text

from core.config import get_settings
from pack_commerce.models import Storefront, StorefrontSubdomain

MAX_DIRECCIONES = 5
_LARGO = 63

ETIQUETA = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

# Servicios de la plataforma, presentes o probables, y nombres que servirían para hacerse pasar por ella o por un
# medio de pago. Solo se mira al tomar un nombre: agregar uno aquí no cierra una tienda que ya lo tenga.
RESERVADOS = frozenset(
    """
    account accounts admin alertas api app assets auth autoconfig autodiscover ayuda bancolombia billing blog cdn
    checkout cloudflare comercial coolify correo cuenta cuentas daviplata demo dev dian docs email facebook factura
    facturacion ftp google grafana help imap img ingreso instagram kibana landing legal login loki mail marketing media
    meta mx n8n nequi ns1 ns2 oauth pago pagar pagos panel pay payments pop privacidad prod prometheus pse qa referidos
    secure security seguridad smtp soporte sso staging static status structurizr studio support terminos test tienda
    tiendas verificacion verificar vista-previa web webhook webhooks webmail whatsapp wiki wompi www
    """.split()
)


def normalizar(texto: str) -> str:
    """«Panadería La 14» → `panaderia-la-14`. Puede quedar vacío."""
    plano = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plano).strip("-")[:_LARGO].rstrip("-")


def bien_formado(nombre: str) -> bool:
    """Una etiqueta DNS. `--` en la tercera posición marca un nombre codificado (`xn--`), que se ve como otro."""
    return ETIQUETA.fullmatch(nombre) is not None and nombre[2:4] != "--"


def reservado(nombre: str) -> bool:
    return nombre in RESERVADOS or nombre.endswith("-test") or "solvershub" in nombre.replace("-", "")


def url_de(subdominio: str) -> str:
    """La dirección pública, sin barra final."""
    return get_settings().tienda_url.replace("{subdominio}", subdominio)


async def libres(session: Any, tenant_id: uuid.UUID, nombres: Iterable[str]) -> set[str]:
    """De `nombres`, los que este negocio puede tomar ahora. El slug de otro negocio cuenta como ocupado."""
    posibles = {n for n in nombres if bien_formado(n) and not reservado(n)}
    if not posibles:
        return set()
    ocupados = await session.execute(
        text(
            "select name from storefront_reserved_names where name = any(:n) "
            "union select slug from tenants where slug = any(:n) and id <> :t"
        ),
        {"n": sorted(posibles), "t": tenant_id},
    )
    return posibles - set(ocupados.scalars())


async def alternativas(session: Any, tenant_id: uuid.UUID, nombre: str) -> list[str]:
    """Hasta tres nombres libres parecidos a `nombre`."""
    base = normalizar(nombre)[:50].rstrip("-") or "mi-tienda"
    candidatos = [base, f"{base}-tienda", f"tienda-{base}", f"{base}-co", *(f"{base}-{i}" for i in range(2, 10))]
    si = await libres(session, tenant_id, candidatos)
    return [c for c in candidatos if c in si and c != nombre][:3]


async def vigente(session: Any, tenant_id: uuid.UUID, storefront_id: uuid.UUID) -> StorefrontSubdomain | None:
    return (
        await session.execute(
            select(StorefrontSubdomain).where(
                StorefrontSubdomain.tenant_id == tenant_id,
                StorefrontSubdomain.storefront_id == storefront_id,
                StorefrontSubdomain.is_current,
                StorefrontSubdomain.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def propio(session: Any, tenant_id: uuid.UUID, storefront_id: uuid.UUID, nombre: str) -> StorefrontSubdomain | None:
    return (
        await session.execute(
            select(StorefrontSubdomain).where(
                StorefrontSubdomain.tenant_id == tenant_id,
                StorefrontSubdomain.storefront_id == storefront_id,
                StorefrontSubdomain.name == nombre,
                StorefrontSubdomain.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def usadas(session: Any, tenant_id: uuid.UUID, storefront_id: uuid.UUID) -> int:
    consulta = select(func.count()).where(
        StorefrontSubdomain.tenant_id == tenant_id, StorefrontSubdomain.storefront_id == storefront_id
    )
    return int((await session.execute(consulta)).scalar_one())


async def poner(session: Any, tienda: Storefront, nombre: str) -> bool:
    """Deja `nombre` como dirección vigente. `False` si otro lo tiene. Exige la tienda bloqueada y el nombre revisado.

    Si dos negocios lo piden a la vez, el segundo espera en la clave primaria y no inserta: no hay error que deshaga
    el resto de la publicación."""
    fila = await propio(session, tienda.tenant_id, tienda.id, nombre)
    if fila is None:
        tomado = await session.execute(
            text("insert into storefront_reserved_names (name) values (:n) on conflict do nothing returning name"),
            {"n": nombre},
        )
        if tomado.scalar_one_or_none() is None:
            return False
        fila = StorefrontSubdomain(tenant_id=tienda.tenant_id, storefront_id=tienda.id, name=nombre, is_current=False)
        session.add(fila)
    anterior = await vigente(session, tienda.tenant_id, tienda.id)
    if anterior is not None and anterior is not fila:
        anterior.is_current = False
    await session.flush()  # el índice único admite una sola vigente: primero sale la anterior
    fila.is_current = True
    await session.flush()
    return True
