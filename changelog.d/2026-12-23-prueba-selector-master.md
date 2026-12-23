## Pruebas

- `test_master_ve_todos_los_tenants` ya no falla cuando otra prueba crea o suspende un negocio al mismo tiempo. Sigue fallando si al master le falta un negocio activo o ve uno que no lo está.
