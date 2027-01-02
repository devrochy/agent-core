## Publicar con reglas hacia agentes de otra conexión, y subsecciones cerradas que sí cierran (2027-01-01)

- Publicar o quitar un agente ya no falla con `ruteo_invalido` porque una regla del Coordinador apunte a un agente que existe en el negocio pero no está en esa conexión: la regla queda inerte ahí (adenda de ADR-0138). Un agente o procedimiento que no existe se sigue rechazando.
- Al guardar los permisos de un colaborador, una subsección en «Sin acceso» dentro de un pack abierto para esa persona ya no hereda el acceso del pack. Pasaba en los que el rol no da, como Facturación.
