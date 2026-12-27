## Confirmar un pedido de la tienda (2026-12-27)

- **Comercio: el negocio confirma o rechaza un pedido contra entrega de la tienda** (HU-TDA-13; ADR-0235 §7).
  `POST /orders/{id}/confirm` guarda quién y cuándo, y el pedido ya no vence. Uno vencido responde 409 `order_expired`;
  con `reabrir` vuelve a tomar su stock y queda confirmado, o responde 409 `out_of_stock` sin cambiar nada.
- `POST /orders/{id}/status` admite `motivo` al cancelar. Reabrir un pedido borra el motivo de su cierre.
- El pedido trae `awaiting_confirmation`, `can_reopen_and_confirm`, `expires_at`, `confirmed_at`, `confirmed_by` y
  `status_reason`.
- El aviso de pedido nuevo tiene texto propio para la tienda. Lo usará el checkout, que todavía no existe.

Sin migración ni variables nuevas.
