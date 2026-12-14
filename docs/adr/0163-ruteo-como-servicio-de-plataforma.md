# ADR-0163 — Ruteo como servicio de plataforma (OSRM propio)

- **Estado:** propuesto (se acepta al firmarse el piloto, D-31 de solvershub-docs).
- **Fecha:** 2026-10-24
- **Contexto:** SPEC-28, HU-INMO-35, P-32 (opción A). **Usa:** ADR-0010 (producción en VPS) y el molde de `core/llm/embeddings.py`.

## Contexto

La vertical calcula el tiempo de desplazamiento desde un inmueble hasta un destino del cliente. El servidor demo público de OSRM no admite uso en producción. Las APIs comerciales cobran por consulta, limitan la caché y sacan el destino del cliente a un tercero. Un pack no puede llamar un servicio interno, porque `ScopedHttp` bloquea IP privadas, loopback y CGNAT (`core/mcp/types.py`).

## Decisión

El ruteo es un **servicio del core** que habla con un contenedor OSRM propio con el extracto de Colombia de OpenStreetMap.

1. **Configuración solo de plataforma**, en `core/routing/config.py` aparte (precedente de `core/geocoding/config.py`, ADR-0154): `ROUTING_PROVIDER` (`none|osrm`), `ROUTING_BASE_URL`, `ROUTING_TIMEOUT_SECONDS`. **v1 solo tiene el perfil carro**: cada perfil es un dataset y un proceso `osrm-routed` aparte. Bici y a pie se agregan si el VPS lo permite.
   - No es configuración del negocio.
   - Con `none`, la función se apaga.
2. **API del core**: `tiempo_de_viaje(origen, destinos, modo)`, que devuelve minutos redondeados a 5. El pack la llama sin HTTP propio.
3. **El servicio no guarda nada.**
   - La caché es del pack, en Redis: `inmo:{tenant_id}:ruta:{inmueble_id}:{celda}:{modo}`, con TTL.
   - Los logs no llevan coordenadas.
4. **Si OSRM no responde**, error de negocio controlado: el pack dice que no está disponible y ofrece las cercanías precalculadas.
5. **Operación**: un contenedor en el VPS con tope de 2 GB de RAM. El extracto de Colombia se construye **fuera del VPS** cada mes (el `osrm-extract` tiene un pico de memoria) y se despliega la imagen.
6. **Sin tráfico en tiempo real ni transporte público** (GTFS) en v1.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Mapbox o Google Matrix vía `ScopedHttp` | Costo por consulta, licencias que limitan la caché, destino del cliente a un tercero |
| OSRM público | Su política no admite uso en producción |
| URL de OSRM como configuración del negocio | Abre SSRF y choca con la `network_allowlist` estática |

## Consecuencias

**Positivas:** sin costo por consulta, datos que no salen de la plataforma, un servicio que otras verticales pueden usar (rutas de cobro, visitas técnicas).

**Negativas / lo que aceptamos pagar:** operar un contenedor más con su memoria y su actualización mensual, y tiempos sin tráfico.

**Qué haría que revisáramos esto:**
- Que, en una muestra de 30 rutas del piloto medidas a mano en hora pico, el error mediano pase del 30 %.
- Que el contenedor pase de 2 GB de RAM en producción.

## Impacto en el código

- `core/routing/` (nuevo).
- `core/routing/config.py` (settings).
- `docker-compose` y despliegue (contenedor OSRM).
- Pack inmobiliario (caché y llamada).

## Adenda 2026-12-11 · HU-INMO-35 (implementación)

- `core/routing/` (`config.py`, `service.py`): `tiempo_de_viaje(origen, destinos, modo)` con la tabla de OSRM (`/table/v1/{perfil}/lng,lat;…`), minutos a 5 (mínimo 5). Settings `ROUTING_PROVIDER` (`none|osrm|fake`), `ROUTING_BASE_URL`, `ROUTING_BASE_URL_BICI`, `ROUTING_BASE_URL_PIE` y `ROUTING_TIMEOUT_SECONDS`.
- **Un servidor por perfil** (§1): `carro`, `bici` y `pie` tienen cada uno su URL; un modo sin URL no está disponible y NUNCA se deriva del tiempo de otro modo.
- **`fake`** (tiempos deterministas por distancia en línea recta) solo para desarrollo, tests y el seed de ejemplo: con `APP_ENV=production` se trata como `none` (molde de `core/llm/embeddings.py`). Un entorno de test desplegado corre con `APP_ENV=production`, así que ahí el camino feliz exige un OSRM real.
- Los logs llevan modo, conteos y duración, nunca coordenadas.
- `docker-compose.yml` trae el servicio `osrm` bajo el perfil `routing` (2 GB). **Pendiente operativo (§5):** el script que construye el extracto de Colombia fuera del VPS y el recurso en Coolify; y la muestra de 30 rutas del piloto en hora pico, que debe medir también el error de rutear entre celdas gruesas.
