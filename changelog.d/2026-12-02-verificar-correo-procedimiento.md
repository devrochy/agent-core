## Procedimiento `contratar_plan` 2.4.0: etapa «verificar correo» (ADR-0219)

- Nueva etapa `verificar_correo` entre `datos` y `confirmar`, con los datos `pide_verificar_correo` (lo calcula la cotización) y `correo_verificado` (lo fija `sub_verificar_correo`). Si el negocio no exige verificar (bandera `VERIFICACION_CORREO_EN_CHAT` apagada o negocio no vendedor), la etapa no aplica y el recorrido es el de siempre.
- `sub_verificar_correo` también está en la etapa `pagar`, por si el cliente cambia de correo y `sub_inscribir` responde `correo_sin_verificar`.
- `sub_verificar_correo` devuelve `correo_verificado: true` solo cuando el código es correcto.
- Playbook `planes.md`: el paso de verificación y la regla de no dar por verificado un correo sin la tool.
- `pack_subscriptions` 0.13.0. La bandera sigue apagada: hay que republicar las releases de los agentes de ventas antes de encenderla (ver el runbook).
