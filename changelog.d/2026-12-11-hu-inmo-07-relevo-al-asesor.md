## Relevo al asesor del caso (2026-12-11)

- HU-INMO-07. El pack inmobiliario se suscribe a `escalation.triggered` (bus en proceso, `host.subscribe`): si la persona de la conversación tiene un inmueble a su nombre con asesor, la escalación se asigna a ese asesor (`escalations.assigned_admin_id`, solo si nadie la tomó) y se le avisa con `send_push_batch`. El asesor se valida contra `tenant_user` del negocio; sin asesor o con uno de otro negocio no se asigna y el aviso del core a los dueños sigue como hoy. Sin cambios en el core ni migración.
