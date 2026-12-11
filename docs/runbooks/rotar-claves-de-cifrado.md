# Rotar las claves de cifrado de producción

HU-ARCH-43 · ADR-0027. Para que producción cifre con claves que no existan en test y para retirar una clave vieja sin perder datos.

**Qué se rota y qué pasa si se cambia sin más**

| Variable | Protege | Cambiarla sin este procedimiento |
|---|---|---|
| `TOKEN_MASTER_KEYS` + `TOKEN_ACTIVE_KEY_ID` | Todo lo cifrado hoy (`gcm:v1:<key_id>:…`): conexiones, configs de habilidades, llaves de IA, sesiones del QR, cuentas de pago, facturación y tokens de Meta | Lo cifrado con la clave quitada **no se puede leer** |
| `MASTER_ENCRYPTION_KEY` | Solo lee el formato Fernet legado | Sin filas Fernet no pasa nada |
| `APP_SECRET_KEY` | Firma (enlaces de archivos, invitaciones, tokens del gestor); no cifra datos | Caducan lo firmado antes; no se pierde información |

## Columnas que cubre el script

Registro en `core/shared/recifrado.py` (`COLUMNAS_CORE`) y `scripts/recifrar_claves.py` (las de los packs: el core no puede importarlos), más los tokens de Meta (`recifrar_tokens` en `core/gateway/meta_token_store.py`):

- AAD vacío: `app_settings.{llm,audio,vision}_api_key_encrypted`, `channel_connections.credentials_encrypted`, `lead_settings.config_encrypted`, `plugin_configs.config_encrypted`, `waweb_sessions.creds_encrypted`.
- AAD por fila: `pack_installations.config_encrypted`, `pack_invoicing_settings.secretos_cifrados`, `pack_payments_accounts.secretos_cifrados`, y los tokens de Meta (tenant + conexión + tipo).

`tests/test_recifrado.py` falla si aparece una columna cifrada nueva que no esté en el registro. Al agregar una, registrarla ahí.

## Fases

**P0 · Inventario y respaldo (solo lectura)**
1. `pg_dump -Fc` de la base de producción a un lugar fuera de la máquina.
2. Dry-run en el contenedor de la API: `docker exec <api> python scripts/recifrar_claves.py`. Informa por columna cuántas filas hay y con qué clave están (`Filas por clave al empezar`). No escribe.

**Preflight de arranque:** con `APP_ENV=production` la API, el worker y el beat se niegan a arrancar si `TOKEN_ACTIVE_KEY_ID` no está entre las claves de `TOKEN_MASTER_KEYS` o si estas están vacías o mal formadas (`verificar_claves_de_cifrado`). Un reinicio con la activa mal escrita falla al arrancar con un mensaje claro, sin imprimir claves, en vez de fallar al guardar el primer secreto.

**Procesos que leen la base y necesitan las mismas claves:** API, worker, beat **y el conector del QR** (`entrypoint-connector.sh`; descifra `waweb_sessions.creds_encrypted` con la misma caja de secretos). En Coolify, comprobar antes de P1 cuáles existen en el ambiente (el de test tiene conector; producción puede tenerlo o no). Un proceso que no conozca la clave activa falla al leer lo re-cifrado.

**P1 · Añadir la clave nueva (sin cambiar nada visible)**
1. Generar: `python -c "import os,base64; print(base64.b64encode(os.urandom(32)).decode())"`. Guardarla en el gestor de contraseñas; no pasarla por chat ni por archivos del repo.
2. En producción (API, **worker, beat y conector del QR con el mismo valor**): `TOKEN_MASTER_KEYS={"k1":"<la actual>","kprod1":"<la nueva>"}` y `TOKEN_ACTIVE_KEY_ID=k1` todavía. Desplegar. Un restart de Coolify reconstruye desde la rama: revisar antes que `develop` esté sano.

**P2 · Cifrar lo nuevo con la clave nueva**
- `TOKEN_ACTIVE_KEY_ID=kprod1` y redesplegar todos los procesos (API, worker, beat y conector). Si uno queda con la activa vieja no se pierde nada: todos conocen ambas.

**P3 · Re-cifrar lo existente**
1. `docker exec <api> python scripts/recifrar_claves.py` (dry-run): `a migrar` debe ser lo esperado y `fallidas` 0.
2. `docker exec <api> python scripts/recifrar_claves.py --apply`. Es idempotente y recorre negocio por negocio bajo RLS. Si dice «cambiadas», alguien guardó mientras corría: volver a correr.
3. Repetir el dry-run: `a migrar` 0 y `Filas por clave` solo con `kprod1`.
4. Probar una conexión de cada tipo (Twilio, Telegram, Meta, QR) y un pago de prueba.

Una fila que no se puede descifrar se lista como `FALLO <tabla> <id> (<clase de excepción>)`, sin valores, y el script sale con código 1. Causas típicas: `UnknownKeyIdError` (la clave con la que se cifró ya no está en `TOKEN_MASTER_KEYS`: restaurarla antes de seguir) o AAD distinto (la fila se movió de lugar).

**P4 · Retirar la clave vieja**
1. Solo si el último dry-run muestra 0 filas con `k1` y 0 en `fernet-legado`, y hay un `pg_dump` reciente.
2. Quitar `k1` de `TOKEN_MASTER_KEYS` en producción y redesplegar todos los procesos. Test conserva la suya: ya no comparten.
3. Si nunca hubo Fernet, cambiar `MASTER_ENCRYPTION_KEY` de producción por un valor nuevo.

**P5 · `APP_SECRET_KEY` y llaves de IA (independientes)**
- `APP_SECRET_KEY` de producción nueva (≥ 32 bytes aleatorios) en API, worker y beat a la vez (y el conector si lo usa). Caducan los enlaces firmados, las invitaciones pendientes y los tokens del gestor emitidos antes. Hacerlo con poco tráfico.
- `LLM_API_KEY` / `OPENAI_API_KEY`: una llave por ambiente en el proveedor; revocar la compartida cuando test tenga la suya.

## Comprobar que producción y test no comparten claves

Comparar por hash, sin imprimir valores: `docker inspect` de la API de cada ambiente, hash de `APP_SECRET_KEY`, `TOKEN_MASTER_KEYS`, `MASTER_ENCRYPTION_KEY`, `LLM_API_KEY` y `OPENAI_API_KEY`. Ninguno debe coincidir.

## Riesgos

- Quitar la clave vieja antes de terminar P3 deja filas ilegibles: por eso P4 exige conteo en 0 y respaldo.
- Un proceso (API, worker, beat o conector del QR) que no tenga la clave activa no puede leer lo re-cifrado: antes de P3 verificar por hash que todos tienen el mismo `TOKEN_MASTER_KEYS`. Cambiarlo en solo uno no pierde datos mientras todos conozcan las dos claves.
- El script nunca imprime ni loguea valores; solo tabla, id de fila y clase de la excepción.
