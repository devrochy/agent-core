## Enlaces a la web en inglés (2026-12-31)

- Los enlaces que arma el backend (invitación, invitación de tester, confirmación del alta, informe de pruebas,
  reporte de clientes, Conexiones › Pagos, escenarios de prueba y retorno de Google Calendar) usan las rutas en
  inglés del panel y de la landing. La API `/api/v1` no cambia.
- **Orden de despliegue:** primero el panel y la landing, después el backend. Con el orden inverso estos enlaces
  darían 404 hasta desplegar la web. Los enlaces viejos siguen funcionando: el panel y la landing los redirigen.
