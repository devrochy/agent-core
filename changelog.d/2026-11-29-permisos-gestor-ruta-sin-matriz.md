## Permisos del gestor en las rutas que la matriz no gobernaba (2026-11-29)

- agent-core#705, punto 1. Decisión del dueño (2026-11-29): enfoque mixto. `PATCH /gestor/carteras/{id}` y
  `…/configuracion` exigen `actualizar_cartera` (el nombre que la APK ya listaba); `POST …/clientes` exige
  `actualizar_cliente`; `PATCH` y `DELETE …/cuotas/{id}` exigen `editar_cuota` y `eliminar_cuota`, y el permiso se
  comprueba antes que la contraseña del gestor.
- `GESTOR_PERMISOS` pasa de 14 a 17. El servidor niega por defecto: los gestores que ya existen no tienen filas de
  `actualizar_cartera`, `editar_cuota` ni `eliminar_cuota`, así que pierden esas tres acciones hasta que el dueño las
  active en la matriz del gestor. No hay migración. El propietario no cambia.
- Pendiente en panel (etiquetas de los tres permisos nuevos) y APK (ocultar los botones sin permiso).
