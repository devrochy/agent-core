## Se retira el camino viejo de formas de pago (2026-12-03)

- ADR-0220, SPEC-59, HU-PAG-08. Quedan solo los tipos de pago por negocio; se quita el camino anterior, sin ventana de adopción.
- **Cambio incompatible de la API:** desaparecen `GET` y `PUT /api/v1/pack/commerce/agents/{agent_id}/payment-forms` (y su 409 `payment_accounts_moved`) y los esquemas `FormasDePagoOut`, `FormasDePagoIn`, `FormaDePagoOut`, `FormaDePagoIn` y `CuentaDeTransferencia`. Las apps viejas (panel y APK anteriores a los tipos) que los llamen reciben 404. Lo reemplazan `/pack/payments/types` y `/pack/commerce/agents/{id}/payment-types`.
- La config de Comercio deja de tener `payment_forms`, `transfer_accounts`, `transfer_proof_required` y `transfer_ocr_enabled` (tampoco son ya campos propios del agente). Una config guardada que aún los traiga carga igual: se ignoran. Comercio 4.11.0.
- Se retiran el job de migración ya cumplido (`scripts/migrar_tipos_de_pago.py`, `core/payments/migracion.py`) y sus pruebas.
- Se conserva `/pack/payments/accounts` (cuentas Wompi a las que apunta el tipo «Pago en línea»).
- Los journeys siembran los mismos tipos y selecciones desde la clave `pagos_del_negocio` de `negocio.json`, ya no desde la config de Comercio; el replay no cambia.
