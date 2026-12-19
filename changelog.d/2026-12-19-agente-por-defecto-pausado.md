## El agente por defecto ya no se pausa en silencio (2026-12-19)

- Enmienda 2026-12-19 de ADR-0200, tras el incidente de producción del 2026-12-15: el negocio estuvo cuatro días sin responder porque la release activa tenía como por defecto a un agente pausado.
- Pausar el agente que atiende por defecto en una release publicada (activa o canary) responde 409 `agent_is_default`. El mensaje nombra la conexión y la versión, y pide publicar antes otra versión con otro agente por defecto. El cálculo usa la release congelada, no el borrador (`core/releases/por_defecto.py`).
- Archivar un agente que sigue en una release publicada responde 409 `agent_in_release`, aunque el borrador ya no lo tenga.
- Una conversación con el episodio abierto en una release vieja donde quedaría sin atender (su dueño y el agente por defecto en pausa) pasa a la release activa.
- Si el estado llega igual (por ejemplo, al publicar una versión con un agente por defecto que ya estaba pausado), el turno se cierra con `blocked_by = default_agent_paused` en vez de `kill_switch` (migración 0172). Además se manda una alerta `critical` a plataforma, una vez al día por negocio y conexión, con el log `agente_por_defecto_pausado`.
