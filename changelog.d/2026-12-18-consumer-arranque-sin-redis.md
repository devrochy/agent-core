## El consumer de entrantes sobrevive a un arranque con Redis caído (2026-12-18)

- `consume_loop` asegura el grupo del stream dentro del bucle de reintentos: si Redis no responde al arrancar la API (o el grupo desaparece en runtime), reintenta en vez de morir. Antes `ensure_group()` estaba fuera del `try` y la task moría sin log; la API seguía «sana» sin procesar ningún entrante aunque Redis volviera. Pasó en test y en prod tras el AOF dañado del 17-dic.
- `core/main.py` registra `tarea_de_fondo_murio` si la task del consumer o del debounce termina con una excepción.
