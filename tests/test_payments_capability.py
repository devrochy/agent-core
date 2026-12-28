"""Capacidad de pagos del core (ADR-0067)."""

from __future__ import annotations

import pytest

from core.payments import PaymentLink, PaymentMethod, payment_registry, qr_png_data_uri


class _Cap:
    plugin_id = "demo_pagos"

    def methods(self) -> list[PaymentMethod]:
        return [PaymentMethod(id="x", label="X")]

    async def create_link(self, *, reference: str, amount: float, description: str = "", method: str | None = None, agent_id=None) -> PaymentLink:
        return PaymentLink(reference=reference, url="https://x", qr_payload="https://x")


def test_registry_filtra_por_pack_habilitado() -> None:
    cap = _Cap()
    payment_registry.register("demo_pagos", cap)
    try:
        assert payment_registry.capability_for({"demo_pagos"}) is cap
        assert payment_registry.capability_for({"otro"}) is None
    finally:
        payment_registry.unregister("demo_pagos")


def test_qr_png_data_uri() -> None:
    assert qr_png_data_uri("") is None
    data = qr_png_data_uri("https://checkout.example/l/x")
    assert data is None or data.startswith("data:image/png;base64,")


async def test_una_pasarela_que_no_sabe_vencer_links_se_rechaza_y_no_cobra():
    from datetime import UTC, datetime

    from core.payments import NO_DISPONIBLE, PaymentCapabilityError, crear_link_con_vencimiento

    class _Vieja:
        async def create_link(self, *, reference: str, amount: float):  # type: ignore[no-untyped-def]
            raise AssertionError("no debe crear el link")

    with pytest.raises(PaymentCapabilityError) as exc:
        await crear_link_con_vencimiento(_Vieja(), expires_at=datetime.now(UTC), reference="r", amount=1)  # type: ignore[arg-type]
    assert exc.value.code == NO_DISPONIBLE


async def test_la_direccion_de_regreso_es_opcional_para_la_pasarela():
    from datetime import UTC, datetime

    from core.payments import crear_link_con_vencimiento

    visto: list[dict] = []

    class _SinRegreso:
        async def create_link(self, *, reference: str, amount: float, expires_at: datetime):  # type: ignore[no-untyped-def]
            visto.append({})
            return PaymentLink(reference=reference)

    class _ConRegreso:
        async def create_link(self, *, reference: str, amount: float, expires_at: datetime, return_url: str | None = None):  # type: ignore[no-untyped-def]
            visto.append({"return_url": return_url})
            return PaymentLink(reference=reference)

    for capacidad in (_SinRegreso(), _ConRegreso()):
        await crear_link_con_vencimiento(  # type: ignore[arg-type]
            capacidad, expires_at=datetime.now(UTC), return_url="https://x.test/pedido", reference="r", amount=1
        )
    assert visto == [{}, {"return_url": "https://x.test/pedido"}]
