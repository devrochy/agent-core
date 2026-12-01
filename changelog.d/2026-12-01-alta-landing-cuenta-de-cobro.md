## Corregido
- Alta directa desde la landing: el cargo de la inscripción se crea con la cuenta Wompi del agente que atiende las inscripciones del vendedor (el único con Suscripciones instalada). Antes salía sin cuenta, el webhook de la cuenta lo descartaba (`wompi_webhook_cuenta_ajena`) y un pago aprobado nunca activaba el alta ni mandaba el correo de acceso. Con cero o varios agentes candidatos no se adivina y se conserva el comportamiento anterior (se registra una advertencia).
- Nueva `core.agents.instalaciones_agente.agentes_con_pack`.
