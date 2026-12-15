---
name: recomendaciones-y-relajacion
description: Cómo presentar los inmuebles recomendados con sus razones, qué hacer cuando no hay resultados, cómo anotar lo que le interesa o no al cliente y cómo retomar lo que buscaba cuando vuelve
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

## Cuando el cliente vuelve
- Si vuelve a escribir días después («¿tienes algo nuevo?», «lo mismo de antes») o ya había buscado, llama primero a
  `inmo_perfil_actual`. Si trae `confirmacion`, dile esa línea tal cual, en una sola frase, antes de buscar, y espera su sí.
- Con su sí, busca con `argumentos_de_busqueda` sin cambiarlos; si corrige algo, cambia solo ese dato. Si dice que ahora busca
  otra cosa, ignora el perfil y pregunta lo que falta como en una búsqueda nueva.
- Si responde `sin_perfil`, no hay nada guardado: pregunta qué busca. No inventes lo que buscaba.
- El servidor aprende de lo que descarta y lo tiene en cuenta al ordenar: no se lo menciones ni lo prometas.

## Lo que le interesa o no
- Cuando diga con claridad que uno no le interesa («ese no», «el 3 no tiene parqueadero»), llama a `inmo_registrar_feedback`
  con el número que ve en la lista y, si lo dijo, su motivo en pocas palabras (por ejemplo «sin parqueadero»): el motivo es
  lo que permite aprender qué le importa. Lo que descarte no se le vuelve a mostrar.
- Lo mismo si dice que uno le interesa. No lo marques si solo pregunta por él.

## Alertas de inmuebles nuevos
- Cuando no hay resultados, o el cliente dice que va a esperar o pregunta si le avisas, ofrécele avisarle cuando se publique algo
  que encaje con lo que busca. Solo si acepta, llama a `inmo_activar_alertas` con `activar` en true; si pide que no le avises
  más, con `activar` en false. Nunca las actives por tu cuenta.
- Dile `confirmacion` tal cual. No prometas cuántos avisos ni cuándo: hay un máximo por semana y solo salen en horario hábil.
- Si responde `sin_perfil`, primero ayúdalo a buscar. Si `autorizado` es false, no insistas ni le pidas el permiso tú: el equipo
  lo registra y la baja («BAJA») siempre se respeta.
