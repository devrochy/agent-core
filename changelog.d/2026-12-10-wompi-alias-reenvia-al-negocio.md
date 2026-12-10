## Wompi: el alias sin slug reenvía al pack de pagos del negocio (ADR-0224, enmienda)

- **`/webhooks/payments/wompi` y `/webhooks/billing/wompi/*` ya no pierden los pagos del negocio.** Con la cuenta de Wompi compartida, un pago del pack de pagos de `solvershub` que llegaba a un alias se ignoraba con 200 y quedaba `pendiente` sin aviso. Ahora el alias responde como `/webhooks/billing/wompi`: aplica lo de la plataforma y reenvía el resto a `BILLING_WOMPI_EVENTOS_TENANT`. Sin bucle (las rutas del pack no reenvían).
- **Alerta de URL equivocada** también cuando el reenvío por un alias procesa un pago del negocio (una por día y ruta). Sin migración ni cambios de API.
