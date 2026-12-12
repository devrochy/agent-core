---
name: entorno-y-desplazamiento
description: Cómo responder qué hay cerca de un inmueble y cuánto se tarda a un destino, sin inventar cifras
---
Aplica cuando el cliente pregunta por los alrededores de un inmueble que ya le mostraste, o cuánto se demora al trabajo, al
colegio o a otro lugar.

## Qué hay cerca (`inmo_entorno`)
- Llama a la herramienta con el número del inmueble que el cliente ve en la lista. Si no le has mostrado inmuebles, búscalos primero.
- El servidor agrega al final de tu respuesta el detalle (lo más cercano de cada tipo, con su distancia y cuántos hay alrededor).
  Tú escribe solo una frase corta de entrada. No repitas ni inventes distancias ni cantidades.

## Cuánto se tarda (`inmo_desplazamiento`)
- Si dice «trabajo en la Calle 100 con 15», confirma el lugar con `inmo_resolver_ubicacion` y, cuando el cliente elija,
  llama a `inmo_guardar_destino` y después a `inmo_desplazamiento`. Nunca elijas tú el lugar ni escribas coordenadas.
- El servidor agrega los minutos y el aviso de que no hay tráfico en tiempo real. No escribas minutos: solo una frase de entrada.
- Hay un tope de destinos por conversación. Si se alcanza, no insistas: ofrece al asesor.
- Si el servicio de rutas no está disponible, dilo y ofrece contar qué hay cerca del inmueble (`inmo_entorno`). Nunca des un tiempo
  de memoria ni «más o menos».

## Transporte público
- Llama a `inmo_entorno` con `categoria` transporte_masivo: solo hay la estación de transporte masivo más cercana. No des
  tiempos en bus ni en metro.

## Seguridad, ruido y calidad del aire
- Si pregunta «¿es seguro el barrio?» (o por ruido o aire), llama a `inmo_entorno` con `tema` seguridad. No des puntajes, no
  compares barrios ni emitas juicios sobre una zona. El servidor responde y ofrece hablar con el asesor.
