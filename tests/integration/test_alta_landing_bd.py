"""HU-UX-06 · Alta pública desde la landing (ADR-0215), contra la BD real.

Cubre lo que los dobles no pueden: el CHECK de `origen` con `landing`, la evidencia de la aceptación en `pedidos_de_alta`,
«un Free por persona» con las variantes de un mismo Gmail, el cupo por correo que falla cerrado, y el aislamiento del
cliente web entre negocios. El router y sus errores HTTP están en `tests/test_alta_landing.py`.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from _alta_helpers import plan_del_catalogo, publicar_documentos
from _api_helpers import uniq
from sqlalchemy import select

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

VERSION_LEGAL = "v1"  # versión de cada documento; la «versión legal» es el juego de las tres (`legal.version_legal`)


@pytest.fixture
def vendedores(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    from core.config import get_settings

    def fijar(*valores: Any) -> None:
        monkeypatch.setenv("PROVISIONING_SELLER_TENANTS", ",".join(str(v) for v in valores))
        get_settings.cache_clear()

    yield fijar
    monkeypatch.delenv("PROVISIONING_SELLER_TENANTS", raising=False)
    get_settings.cache_clear()


async def _vendedor() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("vendedor-landing")
    tid, _ = await onboard_tenant(
        name=f"Vendedor {slug}", slug=slug, packs=["pack_commerce", "pack_subscriptions"]
    )
    return tid


async def _codigo(tid: uuid.UUID, *, precio: int = 0) -> str:
    from pack_subscriptions.planes import obtener

    from core.shared.tenant import tenant_scope

    plan_id = await plan_del_catalogo(tid, plan="free" if precio == 0 else "basic", precio=precio)
    async with tenant_scope(tid):
        return (await obtener(plan_id)).codigo


def _datos(email: str, telefono: str = "+57 300 111 2233") -> dict[str, str]:
    return {
        "nombre": "Ana Pérez",
        "email": email,
        "telefono": telefono,
        "negocio": "Estudio Aurora",
        "vertical": "salud",
    }


async def _inscribir(
    tid: uuid.UUID,
    codigo: str,
    email: str,
    *,
    telefono: str = "+57 300 111 2233",
    version: str = VERSION_LEGAL,
    acepta: Any = True,
    clave: str | None = "auto",
) -> dict[str, Any]:
    """Lo que hace `/confirmar`: cliente web del vendedor + `inscribir(origen="landing")`."""
    from pack_subscriptions.capability import SubscriptionCapabilityImpl

    from core.provisioning import antiabuso, legal
    from core.provisioning.landing import _cliente_web
    from core.shared.tenant import tenant_scope

    if version == VERSION_LEGAL:
        version = legal.version_legal(await legal.documentos_vigentes(tid))
    datos = _datos(email.lower(), telefono)
    huella_correo = antiabuso.huella_de_correo_normalizado(email)
    cliente = await _cliente_web(tid, datos)
    async with tenant_scope(tid):
        return await SubscriptionCapabilityImpl().inscribir(
            customer_id=cliente,
            plan_code=codigo,
            datos_alta=datos,
            origen="landing",
            terminos={
                "acepta_terminos": acepta,
                "canal": "web",
                "clave_cupo": huella_correo if clave == "auto" else clave,
                "aceptacion_externa": {
                    "version_legal": version,
                    "huella_correo": huella_correo,
                    "aceptado_en": "2026-11-29T10:00:00+00:00",
                    "confirmado_en": "2026-11-29T10:05:00+00:00",
                    "ip": antiabuso.huella("ip", "203.0.113.9"),
                    "ua": "abc",
                },
            },
        )


async def _pedidos(tid: uuid.UUID) -> list[Any]:
    from core.db.models import PedidoDeAlta
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            return list(
                (
                    await s.execute(select(PedidoDeAlta).where(PedidoDeAlta.tenant_id == tid))
                ).scalars()
            )


async def test_el_free_desde_la_landing_queda_con_la_evidencia_de_la_aceptacion(vendedores) -> None:
    vendedor = await _vendedor()
    vendedores(vendedor)
    docs = await publicar_documentos(vendedor, version=VERSION_LEGAL)
    codigo = await _codigo(vendedor)

    vista = await _inscribir(vendedor, codigo, f"{uniq('ana')}@empresa.co")

    assert vista["estado"] == "trialing" and vista["inscripcion"]
    (pedido,) = await _pedidos(vendedor)
    assert (
        pedido.gratis is True and pedido.conversation_id is None and pedido.aceptado_en is not None
    )
    acept = pedido.aceptacion
    from core.provisioning import legal

    assert acept["via"] == "landing" and acept["version_legal"] == legal.version_legal(
        await legal.documentos_vigentes(vendedor)
    )
    assert {d["tipo"] for d in acept["documentos"]} == set(docs)
    assert (
        acept["ip"].startswith("ip:")
        and "203.0.113.9" not in str(acept)
        and "huella_correo" not in acept
    )
    assert any(h.startswith("mail:") for h in pedido.huellas) and any(
        h.startswith("tel:") for h in pedido.huellas
    )


async def test_un_free_por_persona_aunque_cambie_la_forma_del_gmail_y_el_telefono(
    vendedores,
) -> None:
    from core.subscriptions import SubscriptionError

    vendedor = await _vendedor()
    vendedores(vendedor)
    await publicar_documentos(vendedor)
    codigo = await _codigo(vendedor)
    await _inscribir(vendedor, codigo, "Ana.Perez+uno@gmail.com", telefono="+57 311 000 0001")

    # Otro cliente web (otro correo escrito), mismo Gmail canónico y otro teléfono: es la misma persona.
    with pytest.raises(SubscriptionError) as error:
        await _inscribir(vendedor, codigo, "anaperez@GMAIL.com", telefono="+57 322 000 0002")
    assert error.value.code == "free_no_disponible"
    assert len(await _pedidos(vendedor)) == 1


async def test_un_plan_de_pago_tambien_registra_la_aceptacion_y_pide_pago(vendedores) -> None:
    vendedor = await _vendedor()
    vendedores(vendedor)
    await publicar_documentos(vendedor)
    codigo = await _codigo(vendedor, precio=200_000)

    vista = await _inscribir(vendedor, codigo, f"{uniq('pago')}@empresa.co")

    assert vista["estado"] == "pendiente_pago"
    (pedido,) = await _pedidos(vendedor)
    assert pedido.gratis is False and pedido.aceptacion["via"] == "landing"


@pytest.mark.parametrize("acepta", [False, "true", None])
async def test_sin_el_true_exacto_no_se_inscribe(vendedores, acepta: Any) -> None:
    from core.subscriptions import SubscriptionError

    vendedor = await _vendedor()
    vendedores(vendedor)
    await publicar_documentos(vendedor)
    codigo = await _codigo(vendedor)
    with pytest.raises(SubscriptionError) as error:
        await _inscribir(vendedor, codigo, f"{uniq('x')}@empresa.co", acepta=acepta)
    assert error.value.code == "terminos_pendientes" and not await _pedidos(vendedor)


async def test_otra_version_legal_no_inscribe(vendedores) -> None:
    from core.subscriptions import SubscriptionError

    vendedor = await _vendedor()
    vendedores(vendedor)
    await publicar_documentos(vendedor)
    codigo = await _codigo(vendedor)
    with pytest.raises(SubscriptionError) as error:
        await _inscribir(vendedor, codigo, f"{uniq('x')}@empresa.co", version="vieja")
    assert error.value.code == "terminos_pendientes"


async def test_sin_clave_de_cupo_se_frena_fallando_cerrado(vendedores) -> None:
    from core.subscriptions import SubscriptionError

    vendedor = await _vendedor()
    vendedores(vendedor)
    await publicar_documentos(vendedor)
    codigo = await _codigo(vendedor)
    with pytest.raises(SubscriptionError) as error:
        await _inscribir(vendedor, codigo, f"{uniq('x')}@empresa.co", clave=None)
    assert error.value.code == "limite_de_altas"


async def test_la_landing_exige_los_campos_como_el_chat(vendedores) -> None:
    from pack_subscriptions.capability import SubscriptionCapabilityImpl

    from core.provisioning.landing import _cliente_web
    from core.shared.tenant import tenant_scope
    from core.subscriptions import SubscriptionError

    vendedor = await _vendedor()
    vendedores(vendedor)
    await publicar_documentos(vendedor)
    codigo = await _codigo(vendedor)
    datos = {**_datos(f"{uniq('x')}@empresa.co"), "telefono": ""}
    cliente = await _cliente_web(vendedor, datos)
    with pytest.raises(SubscriptionError) as error:
        async with tenant_scope(vendedor):
            await SubscriptionCapabilityImpl().inscribir(
                customer_id=cliente,
                plan_code=codigo,
                datos_alta=datos,
                origen="landing",
                terminos={},
            )
    assert error.value.code == "faltan_datos"


async def test_el_cliente_web_es_idempotente_y_no_se_ve_desde_otro_negocio(vendedores) -> None:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.provisioning.landing import _cliente_web
    from core.shared.tenant import tenant_scope

    vendedor, otro = await _vendedor(), await _vendedor()
    correo = f"{uniq('dup')}@empresa.co"
    primero = await _cliente_web(vendedor, _datos(correo))
    segundo = await _cliente_web(vendedor, _datos(correo))
    assert primero == segundo

    async with tenant_scope(otro):
        async with get_session() as s:
            visto = (
                (await s.execute(select(Customer).where(Customer.external_id == correo)))
                .scalars()
                .all()
            )
    assert visto == []


async def test_el_check_de_origen_admite_landing_y_rechaza_otros(vendedores) -> None:
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    vendedor = await _vendedor()
    vendedores(vendedor)
    await publicar_documentos(vendedor)
    await _inscribir(vendedor, await _codigo(vendedor), f"{uniq('ck')}@empresa.co")
    with pytest.raises(IntegrityError):
        async with tenant_scope(vendedor), get_session() as s:
            await s.execute(
                text(
                    "update pack_subscriptions_subscriptions set origen = 'otro' where tenant_id = :t"
                ),
                {"t": vendedor},
            )
