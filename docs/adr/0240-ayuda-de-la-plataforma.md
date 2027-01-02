# ADR-0240 — Ayuda de la plataforma: fuera del motor de agentes y a cargo de SolversHub

- **Estado:** aceptado (por el dueño, 2027-01-01)
- **Fecha:** 2027-01-01
- **Enmienda:** ADR-0117, ADR-0144 y ADR-0208, en qué gasto consume créditos del negocio.

> Resumen público. El documento completo está en el repositorio privado de documentación, en la carpeta de SPEC-64. Los `§`
> que cita el código son los puntos de ese documento; la tabla de abajo dice de qué trata cada uno.

## Contexto

Quien usa SolversHub necesita preguntar cómo se hace algo sin salir del panel o de la app. Un agente del negocio no sirve para
eso: cada turno gasta sus créditos y tiene acceso a sus datos y herramientas.

## Decisión

La ayuda es un módulo del core, `core/ayuda/`, que responde solo con la guía oficial publicada. No usa el motor de agentes, no lee
datos del negocio y su gasto lo paga la plataforma.

| Punto | De qué trata |
|---|---|
| §1 | Módulo y capa (ADR-0237): sin tools, memoria ni agente |
| §2 | La guía se publica por versiones en la base; no se despliega con el código ni está en este repositorio |
| §3 | Se eligen primero las secciones de la guía y luego se responde |
| §4 | El servidor calcula el nivel de quien pregunta con sus permisos; el cliente no lo envía |
| §5 | Responde el modelo de la plataforma, nunca la llave del negocio; el servidor comprueba que cite la guía |
| §6 | Una pregunta se paga una vez, aunque se reintente |
| §7 | El uso `ayuda` se registra con 0 créditos y no cuenta como actividad ni costo del negocio |
| §8 | Límites de uso y tope de gasto mensual de la plataforma |
| §9 | Disponible en todos los planes |
| §10 | Cada persona ve solo sus preguntas; el texto se borra después de un plazo y no va a los logs |
| §11 | Apagada por defecto con `AYUDA_ENABLED` |

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Un agente de sistema en cada negocio | Gasta sus créditos, cuenta en sus métricas y abre herramientas que la ayuda no necesita |
| Un agente en un solo negocio | Mezcla preguntas de todos los negocios y rompe el aislamiento |
| La guía dentro del repositorio | Corregir una página exigiría desplegar |

## Consecuencias

**Positivas:** la guía se corrige sin desplegar, y la ayuda no puede leer ni cambiar la cuenta de un negocio.
**Negativas / lo que aceptamos pagar:** hay que publicar la guía en cada ambiente cuando cambia.
**Qué haría que revisáramos esto:** que baje el acierto al elegir secciones, que el tope se alcance dos meses seguidos o que se
decida que la ayuda lea el estado de la cuenta.

## Impacto en el código

`core/ayuda/`, sus rutas en `core/api/routers/`, sus tareas programadas, las migraciones 0174 a 0176 y las lecturas de gasto en
`core/billing/`.
