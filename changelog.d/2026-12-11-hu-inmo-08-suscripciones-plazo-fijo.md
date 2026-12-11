## HU-INMO-08 · Suscripciones de plazo fijo (ADR-0160)

- `pack-subscriptions` gana contratos de plazo fijo: operación opcional `crear_contrato` (identidad por `referencia_externa`, sin plan, con inicio, día de pago y fin, sin autogestión) y `programar_valor` (valor nuevo sin prorrateo). Migración `pack_subscriptions_0017` (aditiva; `plan_id` admite NULL solo en plazo fijo).
- El cron no cobra después del `fin`, no pausa un contrato por mora y lo termina (`cancelada`, `fin_de_plazo`) cuando ya no tiene cobros pendientes.
- `pause`, `cancel` y `change_plan` rechazan (`sin_autogestion`, con escalamiento) lo que no es del cliente; solo el panel o el pack dueño las ejecutan. Las tools `sub_pausar`, `sub_cancelar` y `sub_cambiar_plan` excluyen esos contratos y, con varias suscripciones, piden cuál (`numero_publico`).
- El alta automática (HU-SH-03) ignora los eventos de plazo fijo. `inscribir` y los planes no cambian.
- ADR-0160 aceptado con adenda de mapeo al contrato v2; adenda en ADR-0177.
