## El filtro «Chat web» de Clientes ya no da 0 (2026-11-28)

- El panel y la APK filtran los clientes del chat web con `channel=webchat` (el id del tipo de conexión), pero el
  cliente guarda el canal `web`, así que la lista, los contadores y la exportación siempre daban 0. `_consulta`
  acepta `webchat` como alias de `web` antes de comparar, para los clientes ya publicados; los demás canales no
  cambian y no hay cambio de contrato ni de datos. Cierra el síntoma de panel#203 y apk#224.
