"""Acciones del programa de referidos que ofrece un pack (HU-REF-06, ADR-0214 §4).

La tool `registrar_codigo_de_referido` la declara el pack de Suscripciones (que ya delega en `core.provisioning`), pero
NO es de «todo agente Suscripciones»: solo el agente de planes del tenant vendedor la lleva, y con un binding
explícito que enciende el master (HU-ARCH-34: sin binding, la versión v3 no la concede ni la ofrece). Por eso la
plantilla no la enlaza sola (`herramienta_propia`) y el reporte de bindings no la da por faltante.
"""

from __future__ import annotations

TOOL_REGISTRAR_CODIGO = "registrar_codigo_de_referido"
ACCIONES_REFERIDOS: frozenset[str] = frozenset({TOOL_REGISTRAR_CODIGO})
GRUPO = "referidos"


def es_de_referidos(tool: str) -> bool:
    return tool in ACCIONES_REFERIDOS


__all__ = ["ACCIONES_REFERIDOS", "GRUPO", "TOOL_REGISTRAR_CODIGO", "es_de_referidos"]
