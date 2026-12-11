## Script de re-cifrado a la clave activa (HU-ARCH-43, ADR-0027)

- **`scripts/recifrar_claves.py`** pasa todo secreto guardado con una clave vieja de `TOKEN_MASTER_KEYS` a la activa, para poder rotar o retirar claves sin perder datos. Dry-run por defecto, `--apply` para escribir, `--tenant <uuid>` para un negocio. Idempotente, por negocio bajo RLS, sin valores en la salida ni en los logs, y con salida 1 si alguna fila no se puede descifrar.
- Cubre las 10 columnas cifradas (incluidas las de facturación y cuentas de pago, que usan AAD por fila) y los tokens de Meta (`recifrar_tokens` en `meta_token_store`). El registro es explícito: `tests/test_recifrado.py` falla si aparece una columna cifrada nueva sin registrar.
- Runbook: `docs/runbooks/rotar-claves-de-cifrado.md`. Sin migración ni cambios de API.
