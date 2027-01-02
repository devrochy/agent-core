"""El grupo de acciones Captar leads: tools del core que necesitan binding (o un procedimiento que las conceda)."""

ACCIONES_CAPTAR_LEADS: frozenset[str] = frozenset({"crear_lead", "calificar_lead", "actualizar_lead"})


def es_de_captar_leads(tool: str) -> bool:
    return tool in ACCIONES_CAPTAR_LEADS
