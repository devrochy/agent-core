"""ADR-0221 §16 · HU-FAC-04 parte 2 · el contrato de las tools de facturación (sin base de datos).

- `additionalProperties: false`, sin `invoice_id`, destino, monto ni número en lo que recibe el modelo.
- Efecto declarado, simulador en las que escriben, `consultar_factura` solo lee.
- Los claims del verificador: «te la envié» solo con `reenviar_factura`; un `consultar_factura` no lo respalda.
- Las acciones de datos (persona y empresa) piden los mismos cuatro datos como requeridos.
"""

from __future__ import annotations

import asyncio

from pack_invoicing.afirmaciones import afirmaciones
from pack_invoicing.datos import ACCION_EMPRESA, ACCION_PERSONA
from pack_invoicing.skills import FacturacionSkill, _clave, _correo_enmascarado, _enmascarar

from core.datos_cliente import Nivel, registro_datos

PROHIBIDOS = {"invoice_id", "factura_id", "destino", "destinatario", "monto", "total", "impuesto", "numero", "order_id", "customer_id"}


def _tools() -> dict:
    return {t.name: t for t in FacturacionSkill().get_tools()}


def test_las_tres_tools_y_su_esquema_cerrado() -> None:
    tools = _tools()
    assert set(tools) == {"registrar_datos_fiscales_cliente", "consultar_factura", "reenviar_factura"}
    for t in tools.values():
        assert t.parameters["additionalProperties"] is False, t.name
        assert not (set(t.parameters["properties"]) & PROHIBIDOS), t.name


def test_efectos_y_simuladores() -> None:
    tools = _tools()
    assert tools["consultar_factura"].solo_lectura and tools["consultar_factura"].side_effect == "read"
    for nombre in ("registrar_datos_fiscales_cliente", "reenviar_factura"):
        t = tools[nombre]
        assert t.side_effects and t.side_effect == "write" and t.simular is not None, nombre
        assert not t.solo_lectura


def test_los_simuladores_no_tocan_la_base_ni_el_tope() -> None:
    tools = _tools()
    reenvio = asyncio.run(tools["reenviar_factura"].simular({}, None))  # type: ignore[arg-type,misc]
    assert reenvio["enlace_nuevo"] is True and "(simulado)" in reenvio["_safe_append"]
    faltan = asyncio.run(tools["registrar_datos_fiscales_cliente"].simular({"nombre": "Ana"}, None))  # type: ignore[arg-type,misc]
    assert faltan["completos"] is False and "correo" in faltan["faltan"]


def test_el_claim_de_envio_solo_lo_respalda_reenviar() -> None:
    claims = {a.label: a for a in asyncio.run(afirmaciones())}
    envio = claims["factura_enviada"]
    assert envio.tools == {"reenviar_factura"}  # `consultar_factura` no prueba que se haya enviado
    for frase in ("Te la envié por aquí", "ya te la mandé", "te lo reenvié", "Te la acabo de enviar"):
        assert envio.patron.search(frase), frase
    assert not envio.patron.search("Tu pedido está en camino")
    datos = claims["datos_fiscales_guardados"]
    assert datos.tools == {"registrar_datos_fiscales_cliente"}
    assert datos.patron.search("Guardé tus datos de facturación") and not datos.patron.search("Necesito tus datos de facturación")


def test_las_acciones_de_datos_piden_los_cuatro_como_requeridos() -> None:
    for accion_id, etiqueta in ((ACCION_PERSONA, "Nombre completo"), (ACCION_EMPRESA, "Razón social")):
        accion = registro_datos.obtener(accion_id)
        assert accion is not None and accion.pack == "pack_invoicing"
        assert {c.clave: c.nivel for c in accion.campos} == {
            "tipo_documento": Nivel.REQUERIDO,
            "id_document": Nivel.REQUERIDO,
            "name": Nivel.REQUERIDO,
            "email": Nivel.REQUERIDO,
        }
        assert accion.campo("name").etiqueta == etiqueta  # type: ignore[union-attr]
        assert accion.tools == ("registrar_datos_fiscales_cliente",)


def test_referencias_y_mascaras() -> None:
    assert _clave("oc 0002") == _clave("OC-0002") == "OC0002"
    assert _enmascarar("1020304050").endswith("050") and "1020" not in _enmascarar("1020304050")
    assert _enmascarar("AB12") == "***2"
    assert _correo_enmascarado("ana@correo.test") == "a***@correo.test"
