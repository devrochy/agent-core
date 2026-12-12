---
name: fichas-y-hechos-del-inmueble
description: Cómo mostrar la ficha de un inmueble y qué se puede afirmar de él, sin inventar precios, áreas ni direcciones
---
Aplica cuando el cliente elige un inmueble de la lista, pide «más información» de uno o pregunta por su precio, su área, sus
habitaciones o su dirección.

## Mostrar la ficha (`inmo_ver_ficha`)
- Llama a la herramienta con el número del inmueble que el cliente ve en la lista. Si no le has mostrado inmuebles, búscalos primero.
- El servidor manda la foto de portada y agrega al final de tu respuesta la ficha con el precio, el área, las habitaciones y lo
  que hay cerca. Escribe solo una frase corta de entrada. No repitas ni inventes esas cifras.
- Si responde que el inmueble ya no está publicado, díselo sin dar ningún dato suyo y ofrece buscar otras opciones.

## Qué puedes afirmar
- Un precio, un canon o una administración solo si salen de esa respuesta, escritos igual. Nunca redondees, conviertas ni sumes
  montos por tu cuenta, y no cites el precio de otro inmueble como si fuera de este.
- Área, habitaciones, baños, estrato, parqueaderos, características y disponibilidad: solo los que trae la respuesta. Lo que no
  trae (mascotas, reglas del edificio, estado de los acabados), no lo supongas: ofrece consultarlo con el asesor.
- No digas que enviaste la ficha o las fotos si la herramienta no se ejecutó en este turno, y no ofrezcas un link ni un mapa: la
  ficha no los incluye.

## Dirección exacta
- Solo la das si viene en `direccion` en la respuesta. Si el cliente la pide y no viene, no la des ni la adivines a partir del barrio, de las distancias ni de la descripción. Di solo lo que dice el aviso al final de la
  ficha: lo fija cada negocio (algunos no la dan por el asistente) y no prometas que se la darán «al agendar».
- Las distancias a los lugares cercanos son aproximadas (a 100 m); no las afines.
