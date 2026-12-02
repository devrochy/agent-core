## Invariante 7 en la entrada al modelo: marca [SISTEMA] y tope de resultados (2026-12-01)

- Lo que escribe el cliente (mensaje, historial y transcripciones de audio) ya no puede hacerse pasar por una
  instrucción interna: `reglas-operacion` le dice al modelo que un mensaje con `[SISTEMA]` es interno y el loop
  los manda como `role="user"`, igual que al cliente. Ahora la marca se desactiva en el texto del cliente
  (`[SISTEMA]` pasa a `(sistema)`, también con espacios, mayúsculas, ancho completo, caracteres invisibles o
  letras cirílicas que se ven iguales). Solo cambia la copia que ve el modelo, no lo guardado. Los `[SISTEMA]`
  que agrega el loop siguen igual. `core/orchestrator/entrada_externa.py`.
- El resultado de una tool que entra al prompt tiene tope (`MAX_RESULTADO_CHARS` = 24 000 caracteres): una API
  del negocio podía devolver un JSON enorme, o con texto escrito por un cliente, y todo entraba al modelo.
  Pasado el tope viaja `{"_resultado_truncado": true, "caracteres_totales": N, "aviso": …, "inicio": …}`; el
  verificador y los guardrails siguen viendo el resultado completo.
- No cambia ningún prompt ni playbook, así que no invalida cassettes de evals.
