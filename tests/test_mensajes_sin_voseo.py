"""Los mensajes que el backend muestra tal cual (errores del panel, avisos al cliente) van en tú, no en voseo (#693).

Los playbooks y las descripciones de tools son instrucciones al modelo, no mensajes al usuario: no se miran aquí.
"""

from __future__ import annotations

import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]

# Archivos con mensajes visibles para el equipo del negocio o su cliente.
ARCHIVOS = [
    "core/admin/collaborators_service.py",
    "core/admin/invitations_service.py",
    "core/subscriptions/tools.py",
    "core/subscriptions/sandbox.py",
    "core/gateway/email_templates/__init__.py",
    "core/admin/templates/colaboradores.html",
    "core/admin/templates/conexiones_waweb.html",
    "packages/pack-calendar/pack_calendar/config.py",
    "packages/pack-cobranza/pack_cobranza/skills.py",
    "packages/pack-cobranza/pack_cobranza/sandbox.py",
]
VOSEO = re.compile(r"\b(podés|tenés|querés|sabés|vinculá|avisanos|escaneá|elegí|revisá|usá|decime|volvé|agregá|necesitás|pagás|reconectá|administrás|confirmá|entendés|aceptás|verificá|reintentá|esperá|arrastrá|ponés|contanos|escribinos)\b", re.IGNORECASE)


def test_mensajes_visibles_no_usan_voseo():
    hallazgos = []
    for ruta in ARCHIVOS:
        for n, linea in enumerate((RAIZ / ruta).read_text(encoding="utf-8").splitlines(), 1):
            if not linea.lstrip().startswith("#") and "_ROTULOS_DE_ENLACE" not in linea and VOSEO.search(linea):
                hallazgos.append(f"{ruta}:{n}: {linea.strip()}")
    assert not hallazgos, "voseo en mensajes visibles:\n" + "\n".join(hallazgos)
