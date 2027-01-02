"""Tipos, áreas y límites del formulario de reportes (ADR-0213 §5).

Las áreas son las secciones de permiso del catálogo (core y packs, ADR-0136) más `otra`: el core no nombra áreas de
los packs. Se excluyen las de plataforma (`tenants`, `qa`), que un negocio no ve. El servidor valida `area` contra
esta misma lista.
"""

from __future__ import annotations

from core.almacenamiento import PERFILES

TIPOS: dict[str, str] = {"error": "Error", "mejora": "Mejora", "idea": "Idea"}
AREA_OTRA = "otra"

MAX_ADJUNTOS = 5
MAX_BYTES_POR_ARCHIVO = PERFILES["feedback"].max_bytes
MAX_BYTES_TOTAL = 25 * 1024 * 1024
MIMETYPES = tuple(sorted(PERFILES["feedback"].mimes))


def _nombres_de_packs() -> dict[str, str]:
    """`{sección: nombre}` de lo que aportan los packs, con los nombres de su menú y nunca con el código interno."""
    from core.plugin_manager import plugin_manager

    nombres: dict[str, str] = {}
    for modulo in plugin_manager.list_modules():
        pack = modulo.display_name or modulo.name or modulo.id
        for item in modulo.admin_menu or []:
            clave = item.get("section_key")
            if clave:
                nombres[clave] = pack if item["label"] == pack else f"{pack} · {item['label']}"
        for clave in getattr(modulo, "section_keys", None) or []:  # permisos sin entrada de menú
            nombres.setdefault(clave, f"{pack} · {clave.partition(':')[2].replace('_', ' ').capitalize()}")
        # Al final: si una sección del menú se llama igual que el pack, se ofrece la sección (es la que preselecciona
        # el panel según la página).
        nombres[modulo.id] = pack
    return nombres


def claves_de_area() -> set[str]:
    """Todo lo que se acepta como área, aunque el formulario no lo ofrezca dos veces con el mismo nombre."""
    from core.admin.permissions import GLOBAL_ONLY_SECTIONS, catalog, pack_section_keys
    from core.plugin_manager import plugin_manager

    secciones = set(plugin_manager.active_ids()) | pack_section_keys(plugin_manager.list_modules())
    return (set(catalog(secciones)) - GLOBAL_ONLY_SECTIONS) | {AREA_OTRA}


def areas() -> dict[str, str]:
    """`{clave: etiqueta}` de las áreas que se pueden reportar, sin nombres repetidos y con `otra` al final."""
    from core.admin.permissions import CORE_SECTIONS

    claves, packs = claves_de_area(), _nombres_de_packs()
    resultado: dict[str, str] = {}
    vistas: set[str] = set()
    for clave, etiqueta in [*CORE_SECTIONS.items(), *sorted(packs.items(), key=lambda par: par[1])]:
        if clave in claves and etiqueta not in vistas:
            vistas.add(etiqueta)
            resultado[clave] = etiqueta
    resultado[AREA_OTRA] = "Otra"
    return resultado
