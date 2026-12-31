# ADR-0239 — La base no importa de arriba y el motor no sabe de packs

- **Estado:** propuesto (fase 4 pedida por el dueño el 2026-12-31; se acepta con el merge del PR)
- **Fecha:** 2026-12-31
- **Precisa:** ADR-0237 (capas del core) y ADR-0238 (SDK de packs).

## Contexto

De los 179 imports hacia arriba que congeló el ADR-0237, 80 salían de la base (`events`, `tools`, `mcp`, `memory`…). Mientras
existan, tocar un canal o el motor obliga a probar también la base. Al revisarlos salieron tres casos: piezas puras guardadas
en una capa alta, módulos que solo conectan capas y pocas preguntas reales de la base hacia arriba.

La propuesta pedía además sacar del motor las reglas de dominio. Se revisaron los cambios de packs que tocaron
`core/orchestrator` o `core/kernel` desde el 10 de noviembre, y a fondo los de diálogo de diciembre. Casi todos agregaron al motor un punto de extensión genérico
(`candidatos`, `inside_of`, `ya_preguntada`, `pregunta`) y dejaron la regla en el pack. Se mueve un dato; los demás se
quedan por lo que explica «Qué se queda».

## Decisión

1. **Lo puro baja.** Playbooks, tarifario, roles, secretos, mensajes, registros y constantes compartidas pasan a `core/shared`,
   `core/ia`, `core/security` o `core/events`. `core.onboarding` ya no importaba nada de arriba: se clasifica en la base.
2. **Lo que conecta capas sube a `core/composicion/`**, en la capa de entrega: handlers de eventos, avisos de packs, tools
   propias del core y sondas. Nadie de abajo la importa, y los packs tampoco.
3. **Lo que la base sí necesita preguntar va por un puerto.** `core/shared/puertos.py` declara ocho consultas con tipos
   (credenciales de una conexión, escalar, packs de un agente…). Las cumple `core/composicion/puertos.py`, que
   `core/__init__.py` conecta sin cargarlo, igual que la plataforma del SDK.
4. **El motor no nombra packs.** Lo que las acciones dejan hecho («visita», «pedido») lo declara cada pack en
   `BaseModule.objetos_de_cierre`. El motor usa la unión de todos los de la plataforma (no los plugins propios de un negocio), así que lo que lee el cliente no cambia.
5. **La lista congelada baja** de 179 a 96 (ninguno sale de la base) y la de packs hacia la entrega, de 20 a 18.

## Qué se queda en el motor

`cierre_repetido` y `verificador/horarios` hablan de horas, montos y confirmaciones. Son reglas del idioma que sirven a todos los
packs, no de un negocio en particular: moverlas obligaría a copiarlas en cada pack.

El verificador también reconoce por su nombre algunas claves de los resultados (`free_slots`, `busy_slots`, `business_hours`,
`payment`, `checkout`). Son una convención entre packs y motor, y cambiarla altera qué respuestas se bloquean: necesita evals con
el modelo real.

Fuera del motor quedan dos nombres de packs: `TOOLS_DEL_CORE_POR_PACK` (`core/mcp/host.py`), que impide que otro pack reclame las
acciones `sub_*` del core, y `LEGACY_SECTION_IDS` (`core/agents/flow.py`), que lee archivos viejos de negocios. La prueba
`tests/test_motor_sin_dominio.py` solo busca ids de packs, no vocabulario.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Un registro por cada consulta, como `payment_registry` | Ocho registros para ocho funciones que tienen un solo dueño |
| Usar solo los packs activos del negocio en `objetos_de_cierre` | Cambiaría respuestas según el negocio; hoy la lista es la misma para todos |
| Mover también `cron_catalog.py` y las listas de Leads | Es parte de migrar cada pack al SDK, que ya declara sus tareas en `pack.json` |

## Consecuencias

- **Positivas:** un cambio en canales o en el motor ya no puede romper la base por un import. Un pack nuevo no edita el motor para
  que su confirmación salga una sola vez.
- **Negativas:** el puerto se resuelve al ejecutar, así que un nombre mal escrito lo detectan los tipos y las pruebas, no el arranque.
  Los imports de los módulos movidos cambian: una rama abierta que los toque tendrá conflictos.
- **Qué haría que revisáramos esto:** que el puerto pase de unas doce consultas: alguna pieza estaría en la capa equivocada.
