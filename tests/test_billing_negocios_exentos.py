"""Negocio de la casa exento del bloqueo por vencimiento y alerta al bloquear (enmienda 2026-12-22 de ADR-0045).

Unitarios, sin base: la lectura del tenant y de la suscripción se reemplazan. El cron completo contra la base
está en `tests/integration/test_billing_enforcement.py`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

CASA = uuid.uuid4()
OTRO = uuid.uuid4()


@pytest.fixture
def exentos(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    from core.config import get_settings

    def fijar(valor: str) -> None:
        monkeypatch.setenv("BILLING_NEGOCIOS_EXENTOS", valor)
        get_settings.cache_clear()

    yield fijar
    monkeypatch.delenv("BILLING_NEGOCIOS_EXENTOS", raising=False)
    get_settings.cache_clear()


def test_lista_de_exentos_ignora_entradas_invalidas(exentos):
    from core.billing.exentos import es_exento, negocios_exentos

    exentos(f" {CASA} , no-es-uuid,, ")
    assert negocios_exentos() == frozenset({CASA})
    assert es_exento(CASA) is True
    assert es_exento(OTRO) is False
    assert es_exento(None) is False


def test_lista_vacia_nadie_exento(exentos):
    from core.billing.exentos import negocios_exentos

    exentos("")
    assert negocios_exentos() == frozenset()


def _sub_vencida() -> SimpleNamespace:
    ayer = datetime.now(UTC) - timedelta(days=1)
    return SimpleNamespace(status="past_due", period_end=ayer, trial_ends_at=None, plan_id="premium")


@pytest.fixture
def lectura(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Reemplaza la lectura del tenant activo y de su suscripción en `enforcement`."""
    from core.billing import enforcement

    estado: dict[str, Any] = {"activo": True, "sub": _sub_vencida()}

    async def cargar(tid):
        return SimpleNamespace(id=tid) if estado["activo"] else None

    async def sub(tid, **_):
        return estado["sub"]

    monkeypatch.setattr(enforcement, "cargar_tenant_activo", cargar)
    monkeypatch.setattr(enforcement, "get_active_subscription", sub)
    return estado


async def test_negocio_exento_opera_con_la_suscripcion_vencida(exentos, lectura):
    from core.billing.enforcement import is_tenant_operational, tenant_operativo

    exentos(str(CASA))
    assert (await tenant_operativo(CASA)).id == CASA
    assert await is_tenant_operational(OTRO) is False  # el resto sigue con el bloqueo duro


async def test_exento_suspendido_no_opera(exentos, lectura):
    """La exención es del billing, no del ciclo de vida: un negocio suspendido o borrado no opera."""
    from core.billing.enforcement import tenant_operativo

    exentos(str(CASA))
    lectura["activo"] = False
    assert await tenant_operativo(CASA) is None


async def test_sin_exentos_el_bloqueo_duro_sigue(exentos, lectura):
    from core.billing.enforcement import tenant_operativo

    exentos("")
    assert await tenant_operativo(CASA) is None


async def test_renovacion_no_cobra_al_exento(exentos, monkeypatch):
    """La plataforma no se cobra a sí misma: sale antes de abrir el `tenant_scope`."""
    from core.billing import renovacion

    def no_debe_abrir(_tid):
        raise AssertionError("no debe leer la suscripción de un exento")

    monkeypatch.setattr(renovacion, "tenant_scope", no_debe_abrir)
    exentos(str(CASA))
    assert await renovacion.renovar_negocio(CASA, now=datetime.now(UTC), dias=5) is None


async def test_alerta_de_bloqueo_critica_y_push_a_vendedores(monkeypatch):
    from core.provisioning import vendedores as vendedores_mod
    from core.shared import alerts
    from core.tasks import billing_lifecycle, push_tasks

    alertas: list[tuple[str, str, str]] = []
    pushes: list[tuple] = []

    async def send_alert(titulo, detalle, severity="warning"):
        alertas.append((titulo, detalle, severity))

    monkeypatch.setattr(alerts, "send_alert", send_alert)
    monkeypatch.setattr(vendedores_mod, "vendedores_configurados", lambda: frozenset({CASA}))
    monkeypatch.setattr(push_tasks.notify_owners_push, "delay", lambda *a: pushes.append(a))

    await billing_lifecycle._alertar_bloqueo(
        billing_lifecycle.NegocioBloqueado(OTRO, "perro-amor", "past_due", "premium", 2)
    )

    assert len(alertas) == 1
    titulo, detalle, severidad = alertas[0]
    assert severidad == "critical"
    assert "perro-amor" in titulo and "past_due" in titulo
    assert "2 conexión(es) activa(s)" in detalle
    assert [p[0] for p in pushes] == [str(CASA)]
    assert pushes[0][3] == {"kind": "negocio_bloqueado_por_plan", "negocio_bloqueado_id": str(OTRO)}


async def test_alerta_de_bloqueo_no_rompe_si_falla(monkeypatch):
    from core.provisioning import vendedores as vendedores_mod
    from core.shared import alerts
    from core.tasks import billing_lifecycle

    async def falla(*_a, **_k):
        raise RuntimeError("slack caído")

    def falla_vendedores():
        raise RuntimeError("config rota")

    monkeypatch.setattr(alerts, "send_alert", falla)
    monkeypatch.setattr(vendedores_mod, "vendedores_configurados", falla_vendedores)

    await billing_lifecycle._alertar_bloqueo(
        billing_lifecycle.NegocioBloqueado(OTRO, "x", "expired", "free", 1)
    )
