## Preflight de arranque de las claves de cifrado (2026-12-11)

- Con `APP_ENV=production` (también test), la API, el worker y el beat no arrancan si
  `TOKEN_ACTIVE_KEY_ID` no está entre las claves de `TOKEN_MASTER_KEYS`, o si estas están vacías o
  mal formadas (JSON inválido, no es un objeto, o una clave que no es base64 de 32 bytes).
- El mensaje nombra la variable y el `key_id`, nunca el valor de una clave.
- Fuera de producción no cambia nada. Vive junto a la guarda de `APP_SECRET_KEY`
  (`verificar_claves_de_cifrado` en `core/config.py`). HU-ARCH-43 / ADR-0027.
