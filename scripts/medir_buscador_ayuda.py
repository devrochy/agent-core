"""Mide el buscador de la ayuda con un conjunto de preguntas (HU-AYU-03). Sin base ni IA: no cuesta nada.

El paquete y las preguntas viven en el repositorio privado de la wiki; aquí no se guarda su contenido.

Uso: python scripts/medir_buscador_ayuda.py <paquete-ayuda.json> <preguntas-ayuda.json> [--detalle]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from core.ayuda.buscador import Indice, Seccion

META = 0.9


def main() -> int:
    ap = argparse.ArgumentParser(description="Mide el buscador de la ayuda.")
    ap.add_argument("paquete", type=Path)
    ap.add_argument("preguntas", type=Path)
    ap.add_argument("--detalle", action="store_true", help="lista cada fallo con lo que encontró")
    args = ap.parse_args()
    paquete = json.loads(args.paquete.read_text(encoding="utf-8"))
    casos = json.loads(args.preguntas.read_text(encoding="utf-8"))
    inicio = time.perf_counter()
    indice = Indice([Seccion(**s) for s in paquete["secciones"]], paquete["sinonimos"])
    print(f"Índice: {len(indice.secciones)} secciones en {(time.perf_counter() - inicio) * 1000:.0f} ms")

    aciertos, tiempos, coberturas = {"ajuste": [], "reserva": []}, [], {}
    for n, caso in enumerate(casos):
        t = time.perf_counter()
        hallazgos = indice.buscar(caso["pregunta"], caso["nivel"])
        tiempos.append((time.perf_counter() - t) * 1000)
        coberturas.setdefault(caso["tipo"], []).append(
            (max((h.cobertura for h in hallazgos), default=0.0), caso["pregunta"])
        )
        if caso["tipo"] != "cubierta":
            continue
        ids = [h.seccion.id for h in hallazgos]
        acierto = bool(set(ids) & set(caso["secciones"]))
        aciertos["reserva" if n % 2 else "ajuste"].append(acierto)
        if args.detalle and not acierto:
            print(f"✗ {'reserva' if n % 2 else 'ajuste'} · {caso['pregunta']}\n    " + "\n    ".join(ids))
    for grupo, lista in aciertos.items():
        print(f"{grupo}: {sum(lista)}/{len(lista)}")
    todos = [a for lista in aciertos.values() for a in lista]
    print(f"Entre las cinco primeras: {sum(todos)}/{len(todos)} ({sum(todos) / len(todos):.0%})")
    print(f"Búsqueda más lenta: {max(tiempos):.1f} ms")
    for tipo, lista in coberturas.items():
        lista.sort()
        print(f"Cobertura {tipo}: " + " ".join(f"{c:.2f}" for c, _ in lista))
        if args.detalle:
            bordes = lista[:6] if tipo == "cubierta" else lista[-6:]
            print("    " + "\n    ".join(f"{c:.2f} {p}" for c, p in bordes))
    return 0 if sum(todos) / len(todos) >= META else 1


if __name__ == "__main__":
    sys.exit(main())
