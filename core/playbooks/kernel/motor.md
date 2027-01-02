---
name: motor
description: Errores de negocio del motor de procedimientos (HU-AOS-05). El modelo los lee como resultado de una acción o de un comando y corrige; el kernel solo rellena nombres validados.
---
## fuera_de_etapa
La acción {accion} no corresponde a la etapa actual ({etapa}) del recorrido en curso. Usa solo las acciones de esta etapa; si el cliente quiere otra cosa, díselo y sigue con lo que falta.
## confirmacion_requerida
Antes de ejecutar {accion} necesito la confirmación explícita del cliente, y el sistema ya se la pide con su propio resumen: no escribas tú otro resumen ni le preguntes si confirma. Cuando el cliente confirme con un sí claro, llama confirmar_tarea y después {accion} con los mismos datos.
## resumen_rechazado
No pude armar el resumen de {accion} con esos datos, así que no se ejecutó nada ni se le pidió confirmar al cliente: no digas que quedó hecho ni le preguntes si confirma. No repitas la misma llamada. Vuelve a consultar con las acciones de esta etapa y, si un dato que fijaste no coincide con lo que devuelven (por ejemplo, un nombre donde va un identificador), corrígelo con actualizar_tarea y llama otra vez la acción. Si no puedes, dile al cliente qué te falta y espera su respuesta.
## falta_confirmacion
Falta la confirmación explícita del cliente: su último mensaje no es un sí claro, así que NO hay nada confirmado ni registrado. No digas que quedó confirmado, registrado o aceptado, ni prometas pasos siguientes (datos de pago, link, envío). Pídele con claridad que responda «Sí, confirmo» o que te diga qué quiere cambiar; una respuesta ambigua no cuenta.
## sin_confirmacion_pendiente
No hay nada pendiente de confirmar en el recorrido en curso.
## sin_tarea
No hay un recorrido en curso.
## dato_desconocido
El dato {dato} no existe en este recorrido.
## dato_del_servidor
El dato {dato} lo fija el sistema, no se puede escribir.
## tipo_invalido
El valor de {dato} no es válido (se espera {esperado}). Pídeselo de nuevo al cliente; no lo adivines.
## enum_invalido
El valor de {dato} no es una de las opciones permitidas. Ofrece las opciones reales al cliente.
## formato_invalido
El valor de {dato} no tiene un formato válido ({esperado}). Pídeselo de nuevo al cliente.
## resolver_rechazo
{dato}: {error}
## resolver_no_disponible
No pude validar {dato} en este momento. Pide disculpas y vuelve a intentarlo más tarde.
## procedimiento_no_disponible
Ese recorrido no está disponible ahora.
## tarea_en_curso
Ya hay un recorrido en curso. Termínalo o cancélalo antes de empezar otro.
## error_interno
No pude registrar el paso del recorrido. Pide disculpas y vuelve a intentarlo.
## argumento_ligado
El valor de {dato} no coincide con el dato vigente del recorrido. Si el cliente pidió cambiarlo, guarda el cambio con actualizar_tarea (con sus mismas palabras): el recorrido vuelve solo a la etapa que corresponde y recalcula lo demás; no lo pases como argumento de otra acción. Si el cliente no pidió cambiarlo, usa el de la tarjeta de estado u omítelo: el sistema lo completa.
## dato_bloqueado
El dato {dato} ya no se puede cambiar: el pedido de este recorrido ya se creó. Si el cliente quiere otra cosa, cancela este recorrido y empieza uno nuevo.
## sin_recorrido
La acción {accion} solo se puede usar dentro de un recorrido y no hay uno en curso. Inicia primero el recorrido con iniciar_procedimiento (procedure_id, uno de: {procedimientos}) y sigue sus etapas: la acción se ofrece cuando toca.
## fuera_de_etapa_falta
La acción {accion} no corresponde a la etapa actual ({etapa}) del recorrido en curso. Para pasar de esta etapa falta: {faltas}. Usa solo las acciones de esta etapa; si el cliente pregunta, explícale en palabras simples qué falta (nunca digas que te falta una herramienta).
## dato_no_dicho
El valor de {dato} no aparece en lo que escribió el cliente en esta conversación. Pídeselo al cliente o usa sus mismas palabras; no lo tomes del perfil del canal ni lo completes.
## confirmacion_vencida
La confirmación que se le pidió al cliente ya venció (pasó más de un turno). Vuelve a llamar {accion} con los mismos datos: el sistema le pedirá la confirmación de nuevo.
## confirmacion_repedida
La confirmación que se le pidió al cliente ya venció (pasó más de un turno): el sistema se la vuelve a pedir con su propio mensaje. No la pidas tú ni la des por hecha.
## fuera_del_agente
La acción {accion} no está disponible para este agente en esta conexión. No insistas con ella: resuelve con las acciones ofrecidas o, si el cliente necesita otra cosa, díselo y sigue con lo que falta.
## dato_despues_de_iniciar
El dato {dato} no se guardó al iniciar el recorrido. Si el cliente ya lo dijo, guárdalo ahora con actualizar_tarea.
## recorrido_sin_abrir
No hay un recorrido abierto. Si en cualquiera de sus mensajes el cliente ya pidió lo que se hace en uno de estos ({procedimientos}), ábrelo ahora con iniciar_procedimiento, antes de responderle, y guarda lo que ya eligió: no le preguntes si quiere que lo hagas ni si lo quiere así, porque ya lo dijo. Si solo preguntó (un precio, si hay, cómo funciona), responde su pregunta sin abrir nada.
## dato_dentro_de_otro
Guardaste {guardado} como {valor} y todavía falta {rotulo}. Si el cliente lo dijo ahí mismo, guárdalo también ahora en {dato} con actualizar_tarea, antes de responderle, y no se lo preguntes: ya lo dijo. Si ahí no está, sigue igual y pídeselo cuando toque; nunca lo adivines.
## datos_del_anterior
El cliente ya dio estos datos en su pedido anterior de esta conversación: {datos}. Guárdalos ahora con actualizar_tarea, todos en una sola llamada y antes de responderle; no se los vuelvas a pedir ni le preguntes si siguen igual: el sistema se los muestra completos antes de cerrar el pedido. Si después dijo algo distinto en cualquier mensaje, vale lo último, y no tomes del anterior lo que dependa de eso: con otra dirección, la ciudad puede ser otra; si es para otra persona, ni el nombre, ni el documento, ni el teléfono. Pídele solo lo que falte y no esté aquí.
## datos_sin_guardar
Todavía no le envíes esa respuesta: en este turno no guardaste nada y al pedido le faltan estos datos: {datos}. Si el cliente ya dio alguno en cualquiera de sus mensajes, guárdalos ahora todos en una sola llamada a actualizar_tarea y después respóndele. No le preguntes si esos datos están bien: el sistema se los muestra completos antes de cerrar el pedido. Si no ha dado ninguno, responde lo mismo que ibas a responder; nunca los adivines.
## resumen_sin_recorrido
Todavía no le envíes esa respuesta: escribiste tú el resumen para confirmar y no hay un recorrido abierto, así que el «sí» del cliente no registraría nada. Ese resumen solo lo envía el sistema; el que ves en la conversación es de algo anterior. Si el cliente pidió lo que se hace en uno de estos ({procedimientos}), ábrelo ahora con iniciar_procedimiento y guarda los datos que ya dio, también los que dijo antes si pidió usar los mismos. Si no pidió nada de eso, respóndele sin escribir un resumen ni pedirle que confirme.
## correo_dudoso
El correo de {dato} parece tener el dominio mal escrito. Antes de seguir, pregúntale al cliente si quiso decir @{sugerido}. Si dice que sí, guarda el correo con @{sugerido}; si confirma que está bien como lo escribió, vuelve a guardarlo tal cual.
## accion_con_lo_confirmado
El cliente ya había confirmado {accion} con los datos de su resumen, así que se ejecutó con esos datos y no con los que enviaste ahora. Cuéntale el resultado tal como lo devolvió la herramienta.
## accion_repetida
La acción {accion} ya falló varias veces en este turno y repetirla no cambia el resultado: no la vuelvas a llamar ahora. Dile al cliente, en palabras simples, qué falta o qué pasó (el error anterior lo dice), pídele lo que necesites y espera su respuesta; no prometas que quedó hecho.
