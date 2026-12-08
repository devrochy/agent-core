"""El panel clásico no enlaza a rutas que ya no existen y dan 404 (#694)."""

from __future__ import annotations

from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
PLANTILLAS = RAIZ / "core" / "admin" / "templates"

# Retiradas del clásico al migrar a la API (ADR-0080): el asistente de WhatsApp y el playground.
RUTAS_RETIRADAS = ("/admin/conexiones/wizard/whatsapp", "/admin/asistente/probar", "/admin/dlq")
# `/admin/conexiones/manual` también (la plantilla meta_manual.html quedó sin ruta).
RUTAS_RETIRADAS += ("/admin/conexiones/manual",)


def test_plantillas_no_enlazan_a_rutas_retiradas():
    hallazgos = []
    for html in sorted(PLANTILLAS.rglob("*.html")):
        if html.name == "meta_manual.html":  # huérfana: nada la renderiza
            continue
        for n, linea in enumerate(html.read_text(encoding="utf-8").splitlines(), 1):
            if "wizard/whatsapp-byok" in linea:  # esas rutas de la API sí existen
                continue
            if any(ruta in linea for ruta in RUTAS_RETIRADAS):
                hallazgos.append(f"{html.relative_to(RAIZ)}:{n}: {linea.strip()}")
    assert not hallazgos, "enlaces a rutas que dan 404:\n" + "\n".join(hallazgos)
