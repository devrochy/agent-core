"""Superpoderes que el servidor activa solo (SPEC de «Lo que sabe», fase 3).

Dos clases de superpoder dejan de ser un interruptor del dueño:

- **Los de pago** (`pago_en_linea`, `comprobar_transferencia`): quedan activos si el agente ofrece ese tipo de
  pago (ADR-0220) y se quitan si ya no lo ofrece. Ni el dueño ni el panel tienen que acordarse de encenderlos: sin
  ellos el agente pierde las etapas y las protecciones de ese cobro («pago confirmado» solo con el dato del servidor).
- **Los siempre activos** (`tomar_pedido` en Ventas): no se pueden apagar.

Cada habilidad declara sus ids en su módulo (`procedimientos_por_tipo_de_pago`, `procedimientos_siempre_activos`);
el core solo los lee, así que no conoce a ningún pack. Esta función es pura: no lee la base ni escribe nada.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Any

from core.releases.procedimientos import parsear_version


def declaraciones(modulos: Iterable[Any]) -> tuple[dict[str, str], tuple[str, ...]]:
    """(`{tipo de pago: id del superpoder}`, ids siempre activos) que declaran los módulos."""
    por_tipo: dict[str, str] = {}
    siempre: list[str] = []
    for modulo in modulos:
        por_tipo.update(getattr(modulo, "procedimientos_por_tipo_de_pago", None) or {})
        siempre.extend(getattr(modulo, "procedimientos_siempre_activos", None) or ())
    return por_tipo, tuple(dict.fromkeys(siempre))


def rango_de(version: str) -> str:
    """El rango compatible con una versión exacta: el mismo que escribe el panel (`^<mayor>.0`)."""
    return f"^{parsear_version(version)[0]}.0"


def derivar(
    contenido: Mapping[str, Any],
    *,
    tipos_ofrecidos: Collection[str],
    versiones: Mapping[str, str],
    permitidos: Collection[str] | None,
    por_tipo: Mapping[str, str],
    siempre: Iterable[str],
) -> dict[str, Any]:
    """El contenido con los superpoderes de pago y los siempre activos al día.

    `versiones` es `{id: versión}` de los superpoderes disponibles con las habilidades del negocio; un id que no
    está ahí (habilidad no instalada) no se toca. `permitidos` es el enfoque del agente: un superpoder fuera de su
    enfoque tampoco se toca, y sin enfoque (`None`: especialista a medida) no se toca nada. Devuelve el mismo contenido si ya estaba al día.
    """
    refs = [dict(r) if isinstance(r, Mapping) else r for r in contenido.get("procedures") or []]
    ids = {r.get("id") for r in refs if isinstance(r, Mapping)}

    def aplicable(pid: str) -> bool:
        # Solo agentes de plantilla (con enfoque): un especialista a medida no vende ni cobra por defecto.
        return pid in versiones and permitidos is not None and pid in permitidos

    quitar: set[str] = set()
    poner: list[str] = []
    for tipo, pid in por_tipo.items():
        if not aplicable(pid):
            continue
        if tipo in tipos_ofrecidos and pid not in ids:
            poner.append(pid)
        elif tipo not in tipos_ofrecidos and pid in ids:
            quitar.add(pid)
    poner += [pid for pid in siempre if aplicable(pid) and pid not in ids and pid not in poner]
    if not quitar and not poner:
        return dict(contenido)
    refs = [r for r in refs if not (isinstance(r, Mapping) and r.get("id") in quitar)]
    refs += [{"id": pid, "version": rango_de(versiones[pid])} for pid in poner]
    return {**contenido, "procedures": refs}


__all__ = ["declaraciones", "derivar", "rango_de"]
