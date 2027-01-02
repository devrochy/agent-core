## Anomalías de la plataforma encontradas en el ciclo de pruebas (2027-01-02)

- Costos: las conversaciones «más costosas» vuelven a abrir; el identificador iba recortado.
- Suscripciones: al inscribir desde el panel con un medio de pago sin configurar, la respuesta trae un aviso. Con transferencia devuelve las cuentas del negocio, y confirmar el pago de una suscripción cancelada explica esa causa.
- Negocios: el alta rechaza un campo que no existe en vez de ignorarlo. Al eliminar un negocio, su nombre también se borra del programa de referidos de otros (ADR-0214).
- Primeros pasos cuenta solo lo que nombra: los productos ya no suman citas ni clientes de cartera.
- «Reportar un problema» usa los nombres del menú, sin repetirlos. El CSV de clientes no repite columnas.
- Conexiones: `GET /api/v1/admin/connections?include_webchat=true` incluye el chat web; sin el parámetro todo sigue igual.
- El rastro de un inicio de sesión fallido guarda si fue en el panel o en la app. El borrador de un Coordinador que no tiene uno responde vacío en vez de «Agente no encontrado».
- `tenant seed` siembra los planes aunque no haya catálogo, y `tenant create --preset` dice cómo crear los agentes. El modo de demostración ya no falla en el chat de prueba, y una cola vacía ya no avisa de un atraso que no existe.
