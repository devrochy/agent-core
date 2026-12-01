## Corregido
- Alta directa desde la landing (HU-UX-06): `inscribir` con `origen='landing'` solo exige los campos que el formulario recoge (nombre, correo, teléfono, negocio, tipo de negocio). Antes, un negocio con `documento` en `campos_de_inscripcion` rechazaba toda alta con `faltan_datos` (422).
- `POST /api/public/altas/{slug}/confirmar` devuelve el token a Redis ante un 422, como ya hacía con el 429: el enlace del correo no se quema por un rechazo que arregla el administrador del negocio.
