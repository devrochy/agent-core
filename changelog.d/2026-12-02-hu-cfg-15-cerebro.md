## Cerebro: valores de los agentes nuevos, sin modelos y con nivel de IA (2026-12-02)

- HU-CFG-15 / ADR-0223. Configuración › Cerebro deja de ofrecer modelos a todos, también al master: `GET/PUT /settings/brain` devuelve `model_primary`, `model_fallback` y `model_router` vacíos y los ignora al guardar (siguen en el contrato porque la APK instalada los lee).
- Nuevo `nivel_ia` en `BrainSettings`/`BrainUpdate` (`agent_defaults.nivel_ia`, sin migración): el nivel de IA con el que nace un especialista nuevo. Con un plan que no lo incluye, `PUT` responde 409 `plan_nivel_ia_not_included` y no guarda nada; si el plan baja después, el agente nuevo nace en Estándar sin error. No cambia los agentes que ya existen.
- `crear_agente` aplica el nivel por defecto al `AgentRecord`; `contenido_base` siembra el modelo de la plataforma (el nivel lo traduce `publicar`).
- El registro de opciones sale de los tres modelos y suma `default_nivel_ia`; la pestaña admin SSR de Cerebro, sin campos de modelo.
