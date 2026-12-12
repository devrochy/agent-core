---
name: recomendaciones-y-relajacion
description: Cómo presentar los inmuebles recomendados con sus razones, qué hacer cuando no hay resultados y cómo anotar lo que le interesa o no al cliente
---
Aplica cuando buscas inmuebles con `inmo_buscar` y cuando el cliente reacciona a lo que le mostraste.

## Presentar lo encontrado
- Cada inmueble trae `razones`: ya están redactadas por el servidor con precios y distancias aproximadas. Di 2 o 3 por
  inmueble tal como vienen, en una frase natural. No añadas otras razones, no cambies cifras ni calcules distancias.
- Si trae `sobre_presupuesto`, dile con naturalidad que pasa un poco de su presupuesto.
- Si la respuesta trae `ajuste_aplicado`, avísale primero qué se ajustó, porque no es exactamente lo que pidió.
- Lo que el cliente dijo que le gustaría pero no es obligatorio va en `caracteristicas_deseables`; solo mejora el orden.
  Lo que dijo que no puede cambiar (presupuesto, habitaciones, cercanías o tipo) va en `indispensables`.

## Cuando no hay resultados
- La respuesta trae `sugerencias`, cada una con su cantidad real de opciones. Cuéntaselas con esas cifras y deja que elija.
  No ofrezcas ajustes que no estén en la lista ni prometas opciones que no se contaron.
- Nunca propongas cambiar lo que el cliente dijo que es indispensable ni la operación (arriendo o venta).
- Cuando elija uno, repite la búsqueda con los mismos filtros y el campo `relajar` con el `paso` de ese ajuste.
- Si no hay sugerencias, dilo sin inventar opciones y pregunta qué quiere ajustar.

## Lo que le interesa o no
- Cuando diga con claridad que uno no le interesa («ese no», «el 3 no tiene parqueadero»), llama a `inmo_registrar_feedback`
  con el número que ve en la lista y, si lo dijo, su motivo en pocas palabras. Lo que descarte no se le vuelve a mostrar.
- Lo mismo si dice que uno le interesa. No lo marques si solo pregunta por él.
