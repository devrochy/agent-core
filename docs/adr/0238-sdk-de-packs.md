# ADR-0238 — SDK de packs: la única puerta a la plataforma

- **Estado:** propuesto (fase 3 pedida por el dueño el 2026-12-31; se acepta con el merge del PR)
- **Fecha:** 2026-12-31
- **Precisa:** invariante 5 y ADR-0237 (el SDK absorbe la lista `packs-sin-entrega`). No toca `agentcore_contracts` (invariante 4).

## Contexto

Un pack importa del core lo que necesite, incluida la capa de entrega. Eso tiene dos costos. Un cambio interno del
core puede romper cualquier pack, y probar un pack pide cargar el core entero: con `pack_personal` importado había 1.101
módulos de Python cargados, 41 del core y Celery entre ellos. Además, agregar una tarea programada a un pack obligaba a editar `core/tasks/cron_catalog.py`.

## Decisión

1. **Paquete `packages/sdk` (`agentcore_sdk`).** Un pack migrado importa de la plataforma solo eso. El SDK no importa el core, ni
   packs, ni canales. Usa `agentcore_contracts`, pydantic y structlog. `agentcore-contracts` no se declara en su `pyproject.toml`: no está en
   PyPI, y quien registre ese nombre podría colar su paquete. Se instala antes, desde `packages/contracts`.
2. **Las definiciones se mudan, no se copian.** `BaseModule`, `BaseSkill`, `MCPTool`, `ToolContext` y `AvisoDeclarado` viven en el SDK.
   `core.mcp.types` y `core.gateway.aviso_registry` reexportan los mismos objetos, así que los packs sin migrar no cambian. La salida
   HTTP con el filtro anti-SSRF (`ScopedHttp`, ADR-0052) se queda en el core; el SDK solo conoce su forma.
3. **Plataforma por contrato** (`agentcore_sdk.plataforma`). El pack pide sesión, negocio en curso, zona horaria, moneda, eventos,
   negocios con el pack y permiso de correr una tarea. Lo cumple `core/plataforma.py`, que delega en lo que ya existía.
   `core/__init__.py` lo conecta: API, worker, beat, CLI, scripts y pruebas quedan cubiertos sin un paso de arranque.
   Ese cable es la única línea nueva en la lista congelada del ADR-0237 (`core -> core.plataforma`); salen cinco y el tope baja de 183 a 179.
4. **Manifiesto `pack_<x>/pack.json`.** Es lo que el core tiene que saber del pack sin importar su código. Empieza con las tareas
   programadas: el catálogo de crons lo lee y el pack marca la función con `@tarea_programada`. El horario está solo ahí. Los demás
   campos (funciones del plan, perfiles de archivo, permisos, datos de prueba) entran con el primer pack que los use.
5. **Las pruebas del pack van con el pack**, en `packages/<pack>/tests`, con `agentcore_sdk.pruebas`: plataforma, sesión y sandbox en
   memoria. La sesión de mentira no ejecuta SQL ni aplica RLS: lo que depende de la consulta sigue en `tests/integration/`.
6. **La regla es cerrada.** El contrato `packs-solo-sdk` de import-linter prohíbe `core`, Celery, FastAPI, Redis y asyncpg a los packs
   migrados, sin excepciones. `tests/test_sdk_de_packs.py` corre las pruebas de cada uno en otro proceso y falla si se cargó el core.
7. **Se amplía con cada pack.** El SDK tiene lo que usa `pack_personal` y nada más. Orden: Conocimiento, Facturación, el resto, y
   Comercio al final, porque usa 30 módulos del core.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| `core/sdk` que reexporta | Importarlo carga el core: no se puede probar un pack solo |
| Una segunda `BaseModule` en el SDK y un adaptador | `plugin_manager.scan()` exige la clase del core y varios servicios comparan sus métodos por identidad |
| Conectar por `entry_points` del core | Pide reinstalar el core en cada entorno; si falta, falla en silencio |
| Llevar al SDK todo lo que usan los diez packs | Congela una API sin haberla probado con un solo caso |

## Medición del piloto

Las mismas 38 pruebas de `pack_personal` que se mudaron, intercaladas en el mismo equipo (cuatro corridas de
cada una, tiempo de reloj): mediana de 16,6 s antes y 4,0 s ahora. Módulos de Python cargados: de 1.101 a 539, ninguno del core. El
pack suma 8 pruebas que antes pedían base o Redis (la tarea de avisos, el alta, la cancelación y el sandbox).

## Consecuencias

- **Positivas:** se trabaja un pack con su propia suite en segundos, y un cambio interno del core ya no lo rompe si la plataforma no
  cambia. Una tarea nueva de un pack migrado no toca el core.
- **Negativas:** un pack migrado que necesite algo nuevo de la plataforma cambia dos lugares (el SDK y `core/plataforma.py`), y el kit
  tiene que seguir al contrato (lo cuida `tests/test_sdk_de_packs.py`). Los ganchos de `BaseModule` que el piloto no usa declaran `Any`
  para los tipos que siguen en el core. Un cambio en `packages/sdk` corre la integración como cambio transversal.
- **El CI todavía no baja por esto:** corre todos los unitarios en cada PR. El ahorro llega cuando haya varios packs migrados y se
  elija qué unitarios correr.
- **Qué haría que revisáramos esto:** que al migrar el segundo pack el SDK crezca con funciones que solo ese pack usa.
