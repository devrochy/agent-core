"""Gate de la facturación simulada (HU-FAC-02, ADR-0221 §7).

El adaptador simulado emite documentos de prueba (`document_type = simulado`, marca «PRUEBA – SIN VALOR»). Solo se
permite en un ambiente de pruebas: `FACTURACION_SIMULADA_PERMITIDA` viene apagada y solo se enciende en las apps de
test (API, worker y beat). `APP_ENV` no sirve de gate porque test corre como `production`.

Este es el ÚNICO módulo que lee esa variable (una prueba de arquitectura lo vigila); un pack no lee el entorno
(invariante 6) y consulta `simulado_permitido()`.
"""

from __future__ import annotations

from core.config import get_settings


def simulado_permitido() -> bool:
    """¿Este ambiente permite emitir documentos simulados? Solo el `True` de la configuración lo enciende."""
    return get_settings().facturacion_simulada_permitida is True
