# ADR-0237 — Capas del core y deuda de imports congelada

- **Estado:** propuesto (fase 2 pedida por el dueño el 2026-12-31; se acepta con el merge del PR)
- **Fecha:** 2026-12-31
- **Precisa:** ADR-001 (monolito modular) e invariante 5 (ningún pack importa de otro).

## Contexto

`.importlinter` cuidaba la frontera entre packs, pero no el orden dentro de `core/`. Al 2026-12-31 hay 183 imports entre
módulos del core que van de una capa baja a una alta; 85 salen de la base (`tools`, `events`, `db`…). Por eso un cambio
pequeño arrastra pruebas de todo el sistema. En diciembre aparecieron 70 imports hacia arriba y no se quitó ninguno: 24
dentro del core y 46 de packs hacia la API, los paneles o las tareas.

Además había huecos: `pack_invoicing`, `pack_voice` y los cuatro `packages/channel-*` no estaban en las reglas, y a
`core/security` le faltaba `__init__.py`, así que el linter no veía sus imports.

## Decisión

1. **Cuatro capas, los imports solo bajan** (contrato `capas-del-core`):

   | Capa | Módulos de `core/` |
   |---|---|
   | Entrega | `api`, `admin`, `main`, `qa`, `metricas`, `tasks`, `plataforma` (ADR-0238) |
   | Canales | `gateway`, `waweb`, `notifications` |
   | Motor y negocio | `orchestrator`, `kernel`, `agents`, `releases`… y `billing`, `leads`, `payments`, `provisioning`… Pueden usarse entre sí |
   | Base | `db`, `shared`, `config`, `events`, `tools`, `llm`, `memory`, `security`… |

   La lista completa está en `.importlinter`. Un módulo nuevo de `core/` tiene que elegir capa.
2. **La deuda se congela, no se arregla aquí.** Los 183 imports quedan escritos uno por uno. El linter falla si aparece otro, y
   también si una línea de la lista ya no hace falta. Cuenta igual un import dentro de una función.
3. **Packs y canales instalables** (contrato `packs-sin-entrega`): pueden seguir usando los 20 módulos de entrega que ya usan
   (`core.api.deps`, `core.tasks.decorators`…), pero ninguno nuevo. Se congela por módulo de destino y no por archivo: los packs
   no tienen otra puerta todavía, y bloquear cada archivo nuevo pararía el trabajo. El SDK de packs (fase 3) absorbe esa lista.
4. **Las listas solo bajan.** `tests/test_capas_core.py` fija los topes (183 y 20; 179 y 20 desde el ADR-0238; 96 y 18 desde el ADR-0239). Subir uno es aceptar deuda y lo decide el dueño.
5. **Nadie queda fuera.** El mismo test falla si un pack o canal no está en las reglas, o si una carpeta de `core/` no tiene `__init__.py`.

## Qué hacer si el linter te frena

- Mover la pieza a la capa que le corresponde: muchas veces el módulo de arriba solo guarda un tipo o una constante.
- Recibir la dependencia por parámetro.
- Declararla en un registro del core y que la capa de arriba se inscriba, como `payment_registry`.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Arreglar los 183 antes de activar la regla | Un cambio enorme y riesgoso; mientras tanto la deuda seguiría creciendo |
| Congelar por pares de carpetas (`core.tools` → `core.agents`) | Deja entrar imports nuevos por un camino ya abierto |
| Separar motor y negocio en dos capas | Hoy se usan en los dos sentidos; se revisa en la fase 4 |

## Consecuencias

- **Positivas:** la deuda deja de crecer sin que nadie lo note, y hay una lista concreta para la fase 4.
- **Negativas:** al ritmo de diciembre, unos 24 imports del core por mes tendrán que buscar otro camino. Mover o renombrar un
  archivo que esté en la lista obliga a cambiar su línea.
- **Qué haría que revisáramos esto:** que el tope suba más de dos veces en un mes: la capa asignada a algún módulo está mal.
