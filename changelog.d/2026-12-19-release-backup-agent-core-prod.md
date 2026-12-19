## Skill `release`: el backup apunta a la base de producción (2026-12-19)

- El paso 9 de la skill `release` volcaba `agent_core`, una base antigua del mismo Postgres, y el respaldo no servía. Ahora vuelca `agent_core_prod`, que es la de producción.
