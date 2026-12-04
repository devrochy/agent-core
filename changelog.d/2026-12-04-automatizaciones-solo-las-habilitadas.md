## Automatizaciones: solo las que el negocio puede usar (2026-12-04)

- HU-CFG-17 (SPEC-37). `GET /api/v1/admin/automatizaciones` ya no lista lo que el plan o la configuración del negocio no admiten: el seguimiento de cotizaciones y el de leads exigen campañas completas, y el de leads y sus recordatorios exigen Captar leads. El detalle, la escritura y el historial de un cron oculto responden 404 y no escriben nada.
- Una sola regla (`disponible_para`) para la lista, la política de los jobs, la escritura y el historial. Un cron oculto no corre y ya no deja «Sin enviar: tu plan no incluye…» en una tarjeta que el dueño no ve; el motivo queda en el log (`cron_negocio_no_disponible`). Si no se puede leer el plan o la configuración, la lista deja pasar y el job no corre.
- El negocio ve la consolidación de memoria y «Cliente esperando respuesta» en el grupo «Plataforma» (el master sigue viéndolas en su módulo). Sin cambios de contrato: `module` ya era un texto libre y el esquema no cambia.
- Los recordatorios de citas no se ocultan por plan: en Free siguen dejando cada recordatorio como `failed` con su motivo (HU-BILL-26).
- Los jobs de leads y de cotizaciones dejan de comprobar el plan por su cuenta (`plan_que_frena`); lo hace la política.
