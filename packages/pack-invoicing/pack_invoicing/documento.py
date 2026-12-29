"""El documento que se emite: ya calculado y completo (ADR-0221 §8, HU-FAC-02).

Lo arma el servicio de emisión (HU-FAC-03) a partir de la factura —con los montos del evento del pedido— y se lo pasa a
un adaptador o al emisor interno. **Nada de aquí se recalcula**: los montos son `Decimal` con dos decimales y el
total es el que ya validó el servicio. Es dato no confiable hacia el PDF, el XML y el proveedor (invariante 7): cada
destino lo escapa por su cuenta.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal

from core.shared.tiempo_negocio import ZONA_POR_DEFECTO

# Tipos de documento (ADR-0221 §7): el valor de la columna `document_type`.
FACTURA_ELECTRONICA = "factura_electronica"
COMPROBANTE_INTERNO = "comprobante_interno"
SIMULADO = "simulado"

LEYENDA_INTERNO = "Documento no válido como factura electrónica"
MARCA_SIMULADO = "PRUEBA \u2013 SIN VALOR"  # con raya (U+2013), tal como lo exige el ADR-0221 §7
# El simulado numera con su propio prefijo y contador, para no mezclarse con los comprobantes internos.
PREFIJO_SIMULADO = "SIM"


def limpio(texto: str | None) -> str:
    """NFKC y sin caracteres de control, de formato ni separadores de línea: lo que llega a un PDF o a un XML."""
    if not texto:
        return ""
    normal = unicodedata.normalize("NFKC", texto)
    # Cs (sustitutos sueltos) y Cn (no asignados, como U+FFFE/U+FFFF) no son legales en XML 1.0 y rompen la emisión.
    return "".join(c for c in normal if unicodedata.category(c) not in {"Cc", "Cf", "Cs", "Cn", "Zl", "Zp"}).strip()


@dataclass(frozen=True, slots=True)
class Parte:
    """Emisor o cliente: los datos que se copian a la factura."""

    tax_id_type: str | None = None
    tax_id: str | None = None
    name: str | None = None
    tax_regime: str | None = None
    address: str | None = None
    email: str | None = None


@dataclass(frozen=True, slots=True)
class Renglon:
    description: str
    quantity: Decimal
    unit_price: Decimal
    line_total: Decimal


@dataclass(frozen=True, slots=True)
class Documento:
    """Un documento por emitir. `invoice_id` y `intento` forman la llave de idempotencia ante el proveedor."""

    invoice_id: str
    intento: int
    document_type: str
    issued_at: str  # ISO 8601, fijado por el servicio: el adaptador no lee el reloj para el documento
    currency: str
    emisor: Parte
    cliente: Parte
    renglones: tuple[Renglon, ...] = field(default_factory=tuple)
    subtotal: Decimal = Decimal("0")
    discount: Decimal = Decimal("0")
    tax: Decimal = Decimal("0")
    total: Decimal = Decimal("0")
    prefix: str | None = None
    # Solo lo trae un documento que ya tiene número (el interno o el simulado lo numera el servicio al emitir).
    number: str | None = None
    # Zona del negocio, para escribir la fecha en el PDF; `issued_at` sigue siendo el instante exacto.
    zona: str = ZONA_POR_DEFECTO

    @property
    def llave(self) -> str:
        """`<invoice_id>:<intento>`: la misma en cada reintento hasta un `rechazo_dian`, que sube el intento."""
        return f"{self.invoice_id}:{self.intento}"
