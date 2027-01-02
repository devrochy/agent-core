# ADR-0241 — Un perfil con entrada propia no hereda la lectura de su pack

- **Estado:** aceptado (aprobado por el dueño el 2027-01-02)
- **Fecha:** 2027-01-02
- **Enmienda:** ADR-0047 §3 (qué hereda un colaborador), ADR-0136 §2 (qué tapa «revocar») y ADR-0056 (qué packs combinan datos en Clientes).

## Contexto

Un gestor de cobranza es una cuenta con rol `colaborador` más un perfil `Gestor` en el pack. Trabaja desde la app de campo, con
sus carteras asignadas y su matriz de permisos. El rol `colaborador` hereda además la lectura de todas las secciones del panel,
pensada para alguien de oficina, así que la misma cuenta tenía dos alcances distintos según por dónde entrara.

## Decisión

1. **Un pack puede decir que una cuenta no hereda su lectura.** Hook opcional `BaseModule.hereda_lectura(tenant_id, admin_id)`
   del SDK, `True` por defecto. Solo se consulta para `colaborador`; propietario, master y tester no cambian.
2. **Cobranza responde según el perfil:**

   | Perfil de gestor | ¿Hereda la lectura de Cobranza? |
   |---|---|
   | No tiene | Sí |
   | `activo` o `inactivo` | No |
   | Quitado en Equipo (`baja`) | Sí: vuelve a ser un colaborador |
   | Eliminado desde Gestores | No |

3. **Un permiso explícito sigue mandando.** Si el dueño quiere que un gestor vea Cobranza en el panel, se la otorga en Equipo.
4. **Clientes combina solo los packs que la cuenta puede ver.** Vale para cualquier pack sin acceso, no solo Cobranza, en la
   lista, la ficha, los filtros y la exportación.
5. **Si el pack no responde**, al leer se niega y al guardar permisos se aborta sin escribir. Guardar sobre una respuesta
   supuesta dejaría permisos que el dueño no pidió.

## Consecuencias

- Un gestor que hoy consulta Cobranza en el panel deja de verla hasta que el dueño se la otorgue.
- El gestor sigue heredando Conversaciones, Clientes, Escalaciones y Agentes, como cualquier colaborador. Cerrarle también eso es
  una decisión de producto aparte.
- Cada consulta de permisos de un colaborador suma una lectura corta por pack que use el hook (hoy, uno).

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Filtrar cada ruta de Cobranza del panel por las carteras del gestor | Duplica en el panel el alcance de la app, y una ruta nueva sin filtro lo rompe |
| Un rol nuevo en `tenant_users` | Toca contratos, migración, panel y app para un solo pack |
| Escribir una fila `none` al crear el gestor | No cubre los que ya existen y se confunde con una decisión del dueño |
| Reutilizar `rol_de_acceso` | Responde a otra pregunta (equipos) y deja de contar al gestor inactivo |
