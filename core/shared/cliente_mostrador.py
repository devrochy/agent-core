"""Cliente genérico del mostrador («mostrador / sin datos», ADR-0230 §6).

Uno por negocio (canal `manual`, clave fija). Tiene pedidos pero no es un cliente real: no aparece en las
listas de Clientes ni cuenta como cliente nuevo o facturable.
"""

from __future__ import annotations

CLIENTE_MOSTRADOR_EXTERNAL_ID = "mostrador:sin-datos"
