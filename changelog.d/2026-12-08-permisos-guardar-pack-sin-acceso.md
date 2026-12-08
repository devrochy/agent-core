## Permisos: «Guardar permisos» ya no vuelve explícito lo heredado y «Sin acceso» a un pack quita sus sub-secciones (#708)

- `set_permissions` solo escribe filas que difieren de lo que el rol ya hereda (antes escribía las 36 secciones explícitas). Con un pack en `none`, las sub-secciones que la grilla manda con su valor heredado no se escriben, así caen a la denegación del pack: el colaborador deja de ver `/pack/cobranza/*` (antes seguían en `read` y la API respondía 200). Una sub-sección con valor distinto al heredado sigue siendo excepción explícita. Sin cambio de contrato ni de esquema.
