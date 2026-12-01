## El hook de guardas protege el panel y la landing de producción (2026-12-02)

- `guards.py` pide confirmación ante comandos que operan sobre el panel (`5tunkm0hek7kjn7zzgggqc5b`) y la landing (`fupeqdguanrrt61pncihbwzf`) de producción, igual que con la API, el worker, el beat, Postgres y Redis. Los UUID de test siguen pasando.
- `docs/despliegue-coolify.md` lista los dos recursos en la tabla de producción.
