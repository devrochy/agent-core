"""Listas de sugerencias para registrar una cuenta de transferencia (ADR-0220, SPEC-59, HU-PAG-09).

Fuente única: el panel y la APK las leen de `GET /api/v1/pack/payments/types/catalogo` y no duplican la lista.
Son SUGERENCIAS, no una lista cerrada: la `config` de una transferencia acepta cualquier texto corto, así que una
entidad que no está aquí (o un tipo de cuenta distinto) se guarda igual.
"""

from __future__ import annotations

BANCOS: tuple[str, ...] = (
    "Bancolombia",
    "Davivienda",
    "BBVA",
    "Banco de Bogotá",
    "Banco de Occidente",
    "Banco Popular",
    "AV Villas",
    "Scotiabank Colpatria",
    "Itaú",
    "Banco Caja Social",
    "Banco Agrario",
    "Bancoomeva",
    "Banco Falabella",
    "Banco Pichincha",
    "Banco GNB Sudameris",
    "Banco Finandina",
    "Banco W",
    "Bancamía",
    "Banco Serfinanza",
    "Banco Mundo Mujer",
    "Lulo Bank",
    "Nu",
    "Rappipay",
    "Coltefinanciera",
)

BILLETERAS: tuple[str, ...] = (
    "Nequi",
    "Daviplata",
    "Bre-B",
    "Movii",
    "Dale!",
    "Ahorro a la Mano",
    "Tpaga",
    "Powwi",
)

TIPOS_DE_CUENTA: tuple[str, ...] = (
    "Ahorros",
    "Corriente",
    "Billetera",
    "Depósito de bajo monto",
)

TIPOS_DE_DOCUMENTO: tuple[str, ...] = ("CC", "NIT", "CE", "Pasaporte", "TI")


def catalogo() -> dict[str, list[str]]:
    """Las listas tal como las sirve la API."""
    return {
        "bancos": list(BANCOS),
        "billeteras": list(BILLETERAS),
        "tipos_de_cuenta": list(TIPOS_DE_CUENTA),
        "tipos_de_documento": list(TIPOS_DE_DOCUMENTO),
    }
