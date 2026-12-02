## Tools del core: `top_k` e `interest` acotados (2026-12-02)

- `search_memories` acota `top_k` a 1–10 (por defecto 3). Antes iba tal cual al `LIMIT` de la búsqueda, y un valor enorme,
  negativo o no numérico daba un volumen de recuerdos inesperado en el prompt o un error.
- `crear_lead` y `actualizar_lead` pasan `interest` por `_limpio` (espacios colapsados, hasta 500 caracteres), como el
  resto de los campos de contacto.
