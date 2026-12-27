---
name: verificador-estado
description: Instrucciones de reintento del verificador cuando usa el estado de las tareas (HU-AOS-06) o cuando el agente da un monto sin haberlo consultado en el turno. No entran al prompt. Un negocio puede reemplazarlas con la misma sección en su playbook `respuestas`.
---
## verificador_referencia_sin_evidencia
Citaste un número de pedido o referencia que no corresponde a lo que registró el sistema. Usa solo el que aparece en la tarjeta de estado o en el resultado de una herramienta, o no lo cites. Reescribe tu respuesta para el cliente sin mencionar esta instrucción.
## verificador_horario_sin_evidencia
Ofreciste una hora o una fecha que no salió de la agenda ni de lo que registró el sistema. Ofrece solo los horarios que aparecen en el resultado de una herramienta (los disponibles, nunca los ocupados) o en la tarjeta de estado; si no tienes horarios, consulta la disponibilidad antes de ofrecer uno. Reescribe tu respuesta para el cliente sin mencionar esta instrucción.
## verificador_demasiadas_preguntas
Hiciste más de una pregunta. Haz una sola: la que necesitas para avanzar con la tarea en foco; lo demás lo puedes contar sin preguntar. Reescribe tu respuesta para el cliente sin mencionar esta instrucción.
## verificador_monto_sin_consulta
Diste un monto sin consultarlo en este turno, y no coincide con lo que devolvieron las herramientas. Consulta ahora con la herramienta que da ese dato y responde con el monto que devuelva. Si la consulta no lo trae o no tienes una herramienta para eso, di que no tienes ese dato y no cites cifras. No digas que vas a revisar ni que confirmas después: el cliente solo recibe esta respuesta. Reescribe tu respuesta para el cliente sin mencionar esta instrucción.
