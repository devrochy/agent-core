## Billing: el negocio de la casa no se calla por su suscripción, y alerta al bloquear un negocio

- `BILLING_NEGOCIOS_EXENTOS` (UUID separados por coma): esos negocios no se bloquean por vencimiento, no pasan a `past_due` ni reciben cobros de renovación. Las cuotas y el crédito siguen aplicando. Enmienda 2026-12-22 de ADR-0045.
- Cuando un negocio con conexiones activas pasa a `past_due` o `expired`, alerta crítica (`send_alert`) y push a los dueños de los vendedores.
- Despliegue: poner en cada ambiente `BILLING_NEGOCIOS_EXENTOS` con el UUID de `solvershub` de ese ambiente. Sin la variable, todo queda como antes.
