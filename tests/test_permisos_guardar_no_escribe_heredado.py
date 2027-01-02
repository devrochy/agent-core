"""#708: «Guardar permisos» no vuelve explícito lo heredado y un pack en «Sin acceso» quita sus sub-secciones."""

from __future__ import annotations

import uuid

from core.admin.collaborators_service import filas_a_escribir

TENANT = uuid.uuid4()
SUBS = ["pack_cobranza:resumen", "pack_cobranza:carteras", "pack_cobranza:cobros"]


def test_lo_heredado_no_se_escribe() -> None:
    grilla = {"pack_cobranza": "read", "pack_cobranza:resumen": "read", "conversations": "read"}
    assert filas_a_escribir(grilla, "colaborador", TENANT, set()) == {}


def test_pack_sin_acceso_quita_sus_subsecciones() -> None:
    grilla = {"pack_cobranza": "none", **dict.fromkeys(SUBS, "read")}  # la grilla manda las subs con su valor heredado
    filas = filas_a_escribir(grilla, "colaborador", TENANT, {"pack_cobranza"})
    assert filas == {"pack_cobranza": "none"}  # sin fila propia, cada sub-sección cae a la fila del pack


def test_subseccion_distinta_de_lo_heredado_es_excepcion_explicita() -> None:
    grilla = {"pack_cobranza": "none", "pack_cobranza:resumen": "write", "pack_cobranza:cobros": "read"}
    filas = filas_a_escribir(grilla, "colaborador", TENANT, {"pack_cobranza"})
    assert filas == {"pack_cobranza": "none", "pack_cobranza:resumen": "write"}


def test_sub_en_none_con_pack_en_none_no_se_repite() -> None:
    grilla = {"pack_cobranza": "none", "pack_cobranza:resumen": "none"}
    assert filas_a_escribir(grilla, "colaborador", TENANT, {"pack_cobranza", "pack_cobranza:resumen"}) == {
        "pack_cobranza": "none"
    }


def test_sub_menor_que_el_pack_explicito_se_escribe() -> None:
    grilla = {"pack_cobranza": "write", "pack_cobranza:resumen": "read"}
    assert filas_a_escribir(grilla, "colaborador", TENANT, set()) == {
        "pack_cobranza": "write",
        "pack_cobranza:resumen": "read",
    }


def test_alcance_global_escribe_lo_pedido() -> None:
    assert filas_a_escribir({"conversations": "read"}, None, None, set()) == {"conversations": "read"}


def test_sub_cerrada_en_un_pack_opt_in_abierto_no_hereda_el_pack() -> None:
    """A-23: el rol no da Facturación, así que `tapan` viene vacío; lo que hay que tapar es la fila del pack."""
    grilla = {"pack_invoicing": "write", "pack_invoicing:config": "none"}
    assert filas_a_escribir(grilla, "colaborador", TENANT, set()) == grilla
