# ADR-0236 — Eliminar un cliente desde el panel

- **Estado:** aceptado por el dueño (2026-12-30)
- **Fecha:** 2026-12-30
- **Enmienda:** ADR-0056 (el `LeadProvider` suma `impide_eliminar`).
- **Contexto:** SPEC-33 «CRM». Lo pidió el dueño al limpiar los clientes de prueba de su negocio.

## Contexto

Clientes permite crear, importar y editar, pero no eliminar. Lo más parecido es «Retirar sus datos» (ADR-0179), que
atiende un pedido del titular y deja la ficha en la lista, y el «Eliminar» de Cobranza, que solo saca de la cartera.
Un cliente de prueba o repetido solo se podía quitar a mano en la base de datos.

Un cliente (`Customer`) tiene un lead, conversaciones y escalaciones, y los packs guardan datos con su id. Marcar solo
al cliente lo deja en la bandeja y en Escalaciones, y los crons de los packs le siguen cobrando o recordando.

## Decisión

1. `DELETE /api/v1/admin/leads/{id}` marca `deleted_at` en el cliente, su lead, sus conversaciones y sus escalaciones,
   en una sola transacción con su registro en `audit_log` (`cliente_eliminado`, solo ids). No hay borrado físico
   (invariante 8).
2. Solo el propietario del negocio o un admin de plataforma. La escritura en la sección Clientes no alcanza, igual que
   para retirar datos.
3. Un pack puede frenar el borrado con `LeadProvider.impide_eliminar(customer_id)`, que devuelve un motivo o `None`. La
   API responde 409 `cliente_con_datos_activos` con los motivos. Frenan: una suscripción sin cancelar, un cliente de
   cartera, una cita agendada por venir, un pedido abierto o despachado y una oportunidad abierta. Se pregunta a todos
   los packs registrados, también a los apagados, y un error en uno corta el borrado.
4. Si la persona vuelve a escribir, entra como un cliente nuevo: los únicos parciales ya lo permiten.
5. Las listas y conteos de conversaciones y escalaciones ignoran las que tienen `deleted_at`.
6. A un cliente eliminado no se le escribe: el turno, el sender y los envíos a segmentos lo comprueban, y sus mensajes en
   cola quedan `failed` con motivo `cliente_eliminado`.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Usar `LeadRelacion.con_datos` como freno | Para Ventas incluye el lead con nombre o teléfono: ningún lead se podría eliminar |
| Cancelar en cascada citas, pedidos y suscripciones | Son acciones con dinero o con avisos al cliente; cada módulo tiene las suyas |
| Usar la supresión del titular (ADR-0164) | Es irreversible y responde a un derecho del titular, no a ordenar la lista |

## Consecuencias

**Positivas:** el dueño ordena su lista sin tocar la base; un borrado por error se puede revertir en la base.

**Negativas:** los datos personales siguen guardados, así que esto no atiende un pedido de supresión. Un pack nuevo con
crons por cliente debe implementar `impide_eliminar`. Entre la consulta a los packs y el borrado hay una ventana corta en
la que puede nacer un dato nuevo del módulo o una conversación por un mensaje que entra a la vez. Los recordatorios de
Personal y las alertas inmobiliarias de un cliente eliminado no se envían, pero sus crons los siguen evaluando.
