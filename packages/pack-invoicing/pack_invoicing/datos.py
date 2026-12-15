"""Acciones de Facturación que piden datos del cliente (HU-FAC-04, ADR-0221 §16, ADR-0179).

Dos acciones, persona y empresa: piden los mismos cuatro datos del perfil del core, con el nivel `requerido` para que
`guardar()` no los aplace de más (son la base legal de facturar). No hay claves nuevas del perfil: la razón social va en
`name` con `tipo_documento = nit`, y `regimen` solo se copia a la factura, nunca al perfil.
"""

from __future__ import annotations

from core.datos_cliente import AccionDatos, CampoPolitica, Nivel, registro_datos

PLUGIN_ID = "pack_invoicing"
ACCION_PERSONA = "facturacion.datos_persona"
ACCION_EMPRESA = "facturacion.datos_empresa"
TOOLS = ("registrar_datos_fiscales_cliente",)


def _campos(nombre: str) -> tuple[CampoPolitica, ...]:
    return (
        CampoPolitica("tipo_documento", "Tipo de documento", Nivel.REQUERIDO, ajustable=False),
        CampoPolitica("id_document", "Documento", Nivel.REQUERIDO, ajustable=False),
        CampoPolitica("name", nombre, Nivel.REQUERIDO, ajustable=False),
        CampoPolitica("email", "Correo", Nivel.REQUERIDO, ajustable=False),
    )


registro_datos.registrar(
    AccionDatos(
        id=ACCION_PERSONA,
        modulo="facturacion",
        pack=PLUGIN_ID,
        etiqueta="Datos de facturación (persona)",
        campos=_campos("Nombre completo"),
        tools=TOOLS,
    )
)
registro_datos.registrar(
    AccionDatos(
        id=ACCION_EMPRESA,
        modulo="facturacion",
        pack=PLUGIN_ID,
        etiqueta="Datos de facturación (empresa)",
        campos=_campos("Razón social"),
        tools=TOOLS,
    )
)
