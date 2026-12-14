# ADR-0160 — Suscripciones de plazo fijo con identidad por referencia

- **Estado:** aceptado (2026-12-11, por decisión del dueño de levantar D-31 y construir con datos de ejemplo; ver la adenda).
- **Fecha:** 2026-10-24
- **Contexto:** SPEC-28, HU-INMO-08 y HU-INMO-23. **Enmienda:** ADR-0106 (suscripciones v1) y ADR-0111 (§4-5: idempotencia por `(referencia, plan)` y `varias_por_cliente`).

## Contexto

Un contrato de arriendo cobra un canon mensual con fecha de inicio, día de pago y fecha de fin. Con `pack_subscriptions` de hoy hay dos problemas:

- **`activate` puede reescribir la suscripción equivocada.** Sin coincidencia de referencia y con `varias_por_cliente=false` o variante nula, toma cualquier suscripción vigente del cliente y, si el precio cambia, la reescribe (`capability.py:196-245`). Para planes eso es lo correcto (HU-SUB-06, HU-SH-04: quien compra un plan pago después de su Free sigue con su suscripción), pero para un contrato es un error.
- **Las tools `sub_*` eligen sin preguntar.** Toman la suscripción más reciente no cancelada, sin parámetro para elegir. Un cliente con gimnasio y arriendo podría pausar el arriendo.

## Decisión

`SubscriptionCapability` acepta suscripciones identificadas por **referencia**, con plazo y sin autogestión.

1. **`activate` con `plazo_fijo=True` y `reference` no vacía** (opt-in explícito):
   - identifica la suscripción solo por `(cliente, reference)`;
   - nunca reutiliza ni reescribe otra suscripción del cliente.
   - **Sin `plazo_fijo`, `activate` conserva exactamente la conducta de ADR-0106 y ADR-0111**, incluida la reutilización de la Free vigente que usa commerce (`pack_commerce/planes.py:107`).
2. **Argumentos opcionales** con `plazo_fijo=True`: `inicio`, `dia_pago`, `fin`, `cobrar_periodo_inicial`, `autogestion` (por defecto `false` en plazo fijo) y `pack_duenio` (el plugin que la creó, que se guarda en la suscripción).
3. **`autogestion=false`:**
   - `pause`, `cancel` y `change_plan` pedidos desde las tools `sub_*` del cliente se rechazan con una pista;
   - solo los ejecutan el panel o el pack dueño, que se identifica pasando `solicitante=<plugin_id>` y se compara contra `pack_duenio`.
4. **Tools `sub_*`:**
   - `sub_pausar`, `sub_cancelar` y `sub_cambiar_plan` excluyen las suscripciones con `autogestion=false`;
   - `sub_consultar` y `sub_link_pago` las incluyen (el arrendatario consulta y paga el canon por chat);
   - con varias candidatas, piden cuál en vez de tomar la más reciente.
5. **Cargos y eventos:**
   - los jobs no generan cargos después de `fin`;
   - `subscription.activated` sigue emitiendo `referencia`; una referencia de contrato (`inmobiliario:contrato:*`) no dispara el alta automática (HU-SH-03).
6. **Antes de mergear** se corren los journeys de suscripciones y los de alta automática (HU-SH-03/04): `activate` lo usan commerce y la plataforma.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Que el pack inmobiliario cobre por su cuenta con pack-payments | Duplica recordatorios, mora, links y eventos de pack-subscriptions |
| Una variante de plan por contrato | Llena el catálogo de "planes" falsos y no resuelve la elección de las tools |

## Consecuencias

**Positivas:** cobros recurrentes por contrato (arriendos, cuotas de crédito, matrículas) sin chocar con las suscripciones de autogestión.

**Negativas / lo que aceptamos pagar:** más ramas en `activate` y en las tools, y tests de no regresión sobre commerce y el alta automática.

**Qué haría que revisáramos esto:** que el modelo de cargos no alcance para el canon (por ejemplo, prorrateos o pagos parciales frecuentes), lo que pediría un pack de cartera.

## Impacto en el código

- `packages/pack-subscriptions/pack_subscriptions/capability.py` y su modelo (columnas de plazo, `autogestion`, `pack_duenio`).
- `packages/pack-subscriptions/pack_subscriptions/jobs.py` (sin cargos después de `fin`).
- `core/subscriptions/tools.py`.
- `core/subscriptions/__init__.py` (contrato y `SubscriptionView` con `autogestion` y `reference`).
- Filtro del alta automática por referencia (`core/shared/events.py`, `CLAVES_DE_CORRELACION`).

## Adenda (2026-12-11): mapeo al contrato v2 (HU-INMO-08)

Este ADR se escribió sobre `activate`, `variante_id` y `referencia_origen`, que el contrato v1 retiró (HU-COM-17, `pack_subscriptions_0013`). Las **decisiones** se conservan; el **mecanismo** pasa a ser el siguiente:

1. **Operación nueva, no kwargs de `inscribir`.** `crear_contrato(...)` es una operación opcional del proveedor (molde de `registrar_pago_externo`; helper `core.subscriptions.crear_contrato`, `None` si el proveedor no la implementa). `inscribir` no cambia: lleva antiabuso, términos, promociones y la tabla `decidir`, y un contrato no pasa por nada de eso. Es el opt-in más estricto de §1.
2. **Sin plan.** `plan_id` admite NULL **solo** con `plazo_fijo` (CHECK en `pack_subscriptions_0017`). Se prefiere a un plan interno oculto, que se filtraría por `listar_planes`, `plan_por_codigo`, la siembra y las métricas por plan, y repetiría la alternativa descartada arriba. **Enmienda ADR-0177 §2** («toda suscripción nace de una inscripción»): los contratos son la excepción, y `inscribir` no los ve (`_vivas_del_cliente` los excluye), así que un cliente con un arriendo puede contratar un plan.
3. **Identidad por referencia.** Columna `referencia_externa` con único `(tenant_id, referencia_externa)` (parcial: sin borrados lógicos). Repetir con los mismos datos devuelve el mismo contrato; con otros, `contrato_distinto`; un contrato cancelado no reutiliza su referencia. Lock advisory por (negocio, referencia). El cliente debe ser del negocio.
4. **Nace `activa`** (el contrato ya se firmó), sin cargo de inscripción: `proximo_cargo` es el primer `dia_pago` desde `max(inicio, hoy)`. `cobrar_periodo_inicial` crea ya ese cargo (pendiente, con link y aviso); un período nunca se da por pagado (un pago por otro canal es `registrar_pago_externo`).
5. **Fin y mora.** El cron no genera cargos con `proximo_cargo > fin` y, tras el último, el contrato sin cargos pendientes pasa a `cancelada` con motivo `fin_de_plazo`. Un contrato en mora **no se pausa** y, vencido, **sigue acumulando** canon (la gestión de mora es HU-INMO-24). `pause` de un contrato se rechaza siempre (`contrato_no_se_pausa`): pausar apagaría el canon y `resume` saltaría meses.
6. **Autogestión.** `pause`, `cancel` y `change_plan` ganan `solicitante` y `actor`. Con `autogestion=false` solo pasan el panel (`actor` `admin:<correo>`) o el pack dueño (`solicitante == pack_duenio`); el resto, incluido el asistente (`actor="asistente"`), recibe `sin_autogestion` con `escalate`. `pack_duenio` y `solicitante` son cadenas que declara quien llama (código del mismo binario), no una identidad verificada; `change_plan` de un contrato siempre falla (`contrato_sin_plan`).
7. **Tools `sub_*`.** `sub_pausar`, `sub_cancelar`, `sub_cambiar_plan` (y las del procedimiento de cambio) excluyen las de `autogestion=false`; `sub_consultar` y `sub_link_pago` las incluyen. Con varias candidatas piden cuál: parámetro opcional `numero_publico`, validado contra las suscripciones del propio cliente (el dato del modelo no se confía).
8. **Valor programado.** `programar_valor(id, valor, desde)` guarda `cambio_programado={valor_periodo, desde}` (sin `plan_id`); `generar_cargo_de` lo aplica sin prorrateo al cargo que empieza en esa fecha o después.
9. **Evento.** `subscription.activated` sigue emitiendo `referencia = numero_publico` (correlación de tareas) y suma `referencia_externa` y `plazo_fijo`; el consumer del alta automática (HU-SH-03) ignora `plazo_fijo`, sin conocer prefijos de ninguna vertical.
10. **Firmas.** `SubscriptionView` gana `referencia_externa`, `plazo_fijo`, `autogestion`, `fin`; los kwargs nuevos tienen valores por defecto que conservan la conducta anterior (precedente: `monto_esperado`). `@agentcore/contracts` no se toca.

**Verificación:** `tests/integration/test_subscription_plazo_fijo.py` y `tests/test_subscriptions_tools_plazo_fijo.py`; los journeys de suscripciones y de alta automática (HU-SH-03/04) corren en CI de la rama.

