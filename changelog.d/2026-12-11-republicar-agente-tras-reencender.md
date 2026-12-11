## Volver a encender una acción y republicar deja vigente esa versión (HU-AOS-67, migración 0169)

- `versiones.publicar` solo deduplica contra la versión más reciente del agente. Antes, apagar una acción (v2) y volver a encenderla devolvía la v1 con `created: false` y dejaba vigente la v2: el lint de opciones (`validar`) y el build de la release seguían viendo la acción apagada. Ahora esa publicación crea la v3 con el contenido de la v1.
- Migración 0169: `uq_agent_versions_contenido_flujo_horario` deja de ser único (mismo nombre y columnas, solo índice). El downgrade lo vuelve único solo si no hay contenido repetido.
