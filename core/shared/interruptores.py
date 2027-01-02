"""Interruptores del verificador del core (ADR-0119): nombres reservados que un pack no puede usar."""

# Interruptores por negocio, en `disabled_guardrails` como los
# guardrails de los packs. Los nombres de los guardrails que el verificador
# reemplazó siguen valiendo (un negocio que los había apagado los mantiene apagados).
TOGGLES = ("verificador_cierre", "verificador_links", "verificador_montos")
ALIAS = {
    "crm_amount_check": "verificador_montos",
    "crm_completion_check": "verificador_cierre",
}
