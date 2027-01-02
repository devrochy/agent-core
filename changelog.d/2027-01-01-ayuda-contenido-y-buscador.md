## Ayuda de la plataforma: contenido y buscador (2027-01-01)

- HU-AYU-03 (SPEC-64, ADR-0240). `core/ayuda/`: el master publica versiones de la wiki en
  `/api/v1/platform/ayuda/contenido`, vuelve a una anterior y el cambio se toma sin desplegar. Buscador por palabras en
  memoria, con sinónimos, corrección de faltas y filtro por nivel de quien pregunta.
- `core/ayuda/selector.py`: el modelo elige cinco secciones desde la lista de títulos de su nivel y las palabras suman
  hasta tres; si el modelo falla, quedan las palabras. Todavía nadie lo llama: llega con HU-AYU-04.
- Migraciones 0174 (`ayuda_contenido`, `ayuda_avisos`, de sistema) y 0175 (`ayuda_consultas`, con RLS forzada, y tres
  funciones definer que no devuelven texto).
- `scripts/medir_buscador_ayuda.py` mide el acierto con preguntas y contenido que viven fuera de este repositorio.
