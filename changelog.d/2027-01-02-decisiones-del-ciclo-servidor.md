## Decisiones del ciclo de pruebas, servidor (2027-01-02)

- **Historial de accesos:** registrar un equipo a mano y bloquearlo ya quedan en el historial, y los eventos dicen quién hizo la acción (`actor`). El bloqueo usa el tipo nuevo `dispositivo_bloqueado`: migración `0179`, que va antes que el código (A-40).
- **Conexiones:** el único especialista de una conexión se puede quitar y, después de publicar la versión, archivar. Desde esa versión atiende el Coordinador (A-109, adenda de ADR-0205).
