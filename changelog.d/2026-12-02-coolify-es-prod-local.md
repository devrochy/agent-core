## `coolify.sh`: `es_prod` ya no pisa el alias del deploy

- `es_prod` recorría los alias de producción con una variable `a` global, que pisaba el `$a` de `cmd_deploy`. El guard rechazaba todo deploy de test con «el contenedor … no tiene environmentName=test» (comparaba contra el contenedor de la landing de producción). Ahora `a` es local. El guard sigue rechazando producción.
