## La supresión del titular borra su pin de ubicación; el vínculo no registra el teléfono (2026-12-14)

- `suprimir_titular_del_negocio` pone en NULL `messages.ubicacion` (pin del cliente, HU-INMO-02) de las conversaciones del titular y lo informa en `ubicaciones`. El mensaje queda; la columna es del core y ningún pack la limpiaba (Ley 1581). Sin migración.
- `acceso_vinculo_fallido` registra solo el tipo del error: el DETAIL de Postgres de un `IntegrityError` trae el `external_id` (teléfono o id de Telegram).
