## La recuperación al arrancar ya no contesta mensajes viejos (2026-12-22)

- Al reiniciar la API se contestaban todos los mensajes sin respuesta, sin importar su antigüedad y aunque el
  negocio tuviera el plan vencido. Ahora los dos barridos (arranque y periódico) solo recuperan mensajes de la
  última hora y de negocios que pueden operar. Lo más viejo queda en la bandeja para una persona.
