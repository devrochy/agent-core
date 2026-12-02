# Verificación del correo por código en el chat (runbook)

ADR-0219. En un negocio **vendedor**, antes de inscribir por chat el cliente prueba que controla su correo: recibe un
código de 6 dígitos y lo escribe en la conversación. Está **apagada por defecto**.

## 1. Encenderla en un entorno

No se enciende sola. Orden, por entorno (test primero):

1. Desplegar el backend con la tool `sub_verificar_correo` y publicar la versión de `contratar_plan` que tiene la etapa
   `verificar_correo` (PR del procedimiento). Republicar las releases de los agentes de ventas.
2. Comprobar que el **SMTP de sistema** está configurado en ese entorno (`SYSTEM_SMTP_HOST` y `SYSTEM_SMTP_FROM`). Sin él,
   `sub_verificar_correo` responde `verificacion_no_disponible` y ninguna contratación por chat se completa.
3. Poner `VERIFICACION_CORREO_EN_CHAT=true` en la API y en el worker, y reiniciar.
4. Probar una contratación por chat con un correo propio: llega el código, se escribe, y la inscripción avanza.
5. Antes de encender, revisar las inscripciones en `pendiente_pago` que ya traen un correo sin verificar: al reintentar
   el pago desde el chat el candado les pedirá verificarlo.

Si algo sale mal, `VERIFICACION_CORREO_EN_CHAT=false` y reiniciar devuelve el comportamiento anterior (sin candado y sin
etapa: el slot `pide_verificar_correo` vuelve a ser falso).

## 2. Qué mirar

- Logs `verificacion_correo_sin_redis`, `verificacion_correo_envio_fallo`: el servicio no pudo enviar o leer el estado.
  Mientras dure, el cliente oye «no se pudo verificar ahora» y se deriva a una persona.
- Volumen de envíos: el cupo es de 300 por día por vendedor (`VERIFICACION_CORREO_POR_VENDEDOR_DIA`). Un pico anormal es
  una señal de abuso y de riesgo para la reputación del remitente de sistema.
- Los cupos se ajustan por entorno: `VERIFICACION_CORREO_POR_CORREO_DIA` (3), `..._POR_CLIENTE_HORA` (5),
  `..._INTENTOS` (5), `..._ESPERA_S` (60), `..._TTL_CODIGO_S` (900), `..._TTL_MARCADOR_S` (7200).

## 3. «Una persona legítima no puede verificar su correo»

El cupo por correo (3 envíos por 24 h, sumando todos los clientes y sin distinguir `+etiqueta` ni puntos de Gmail) puede
estar lleno por alguien que pidió códigos para esa dirección. Los intentos rechazados no alargan el bloqueo: pasa solo
24 h después del primer envío que sí salió.

Mientras tanto, el cliente puede:

- contratar por la **landing** (el alta pública con «Comprar ahora»), que tiene su propio cupo y su propia verificación (ADR-0215); o
- pedir que una persona del equipo haga el alta desde el panel (origen `panel`, que no pasa por este candado).

Un envío a la vez por correo: mientras un código se está enviando (hasta 45 s) otra conversación con el mismo correo
recibe `limite_alcanzado`. Los logs de fallo registran solo el tipo de error, nunca la dirección.

No hay hoy una acción de «liberar» el cupo de una dirección. Si hiciera falta, es un cambio de código (un comando del
CLI) y no un `DEL` a mano en Redis: las claves llevan una huella con clave del correo, no el correo en claro (el correo pendiente sí está en claro dentro del hash `vercorreo:pend:*`, que vence a los 15 minutos).

## 4. Lo que no cubre

Verifica **control del buzón**, no identidad. Un correo puede seguir recibiendo hasta 3 códigos por día (sin enlace ni
negocio creado). Ver «Riesgos» del ADR-0219.
