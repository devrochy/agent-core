"""Plan de la migración de datos a tipos de pago (ADR-0220, HU-PAG-04): reglas puras, sin base ni red.

Antes: cada agente de Ventas guardaba sus cuentas de transferencia y sus formas de pago en la config de su instalación,
cada agente con Pagos guardaba la cuenta Wompi que usaba, y cobranza tenía una cuenta informativa. Ahora el negocio
registra TIPOS y cada agente guarda, a lo sumo, una selección.

`planear` recibe lo que había y devuelve qué tipos crear (sin repetir los que ya existen: idempotente) y qué selección
guarda cada agente. Un agente solo recibe selección si lo que ofrecía hoy difiere del valor por defecto (todo lo activo
que no es en línea y el pago en línea predeterminado): así quien no personalizó nada sigue sin fila propia.

No inventa cuentas de pasarela: un agente con Pagos instalado y sin cuenta guardada cobraba con la config del negocio
(`plugin_configs`, otra URL de webhook): registrar esa cuenta cambia el webhook, así que se avisa y lo hace una persona.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from core.payments.tipos import CONTRA_ENTREGA, PAGO_EN_LINEA, TRANSFERENCIA, Tipo

CLAVE_CONTRA = "c"
_METODO_CONTRA, _METODO_TRANSFERENCIA, _METODO_LINEA = "efectivo_contraentrega", "transferencia", "pago_en_linea"


@dataclass(frozen=True)
class AgenteEntrada:
    """Lo que un agente guardaba (config de sus instalaciones de Comercio y Pagos, ya fusionada con la del negocio)."""

    agent_id: uuid.UUID
    tiene_comercio: bool
    tiene_pagos: bool
    cuenta_id: str | None  # la cuenta Wompi que eligió en su instalación de Pagos
    cuentas: list[dict[str, Any]]  # `transfer_accounts`
    formas: list[dict[str, Any]] | None  # `payment_forms`; None = sin configurar (se deducía)
    proof: bool = True
    ocr: bool = True


@dataclass(frozen=True)
class TipoNuevo:
    clave: str
    kind: str
    nombre: str
    config: dict[str, Any]


@dataclass
class Plan:
    crear: list[TipoNuevo] = field(default_factory=list)
    selecciones: dict[uuid.UUID, list[str]] = field(default_factory=dict)  # agente → claves (contra, transferencias, en línea)
    avisos: list[str] = field(default_factory=list)


def _clave_transferencia(cuenta: dict[str, Any]) -> str:
    return f"t:{str(cuenta.get('entity') or '').strip().lower()}|{str(cuenta.get('accountNumber') or '').strip()}"


def clave_visible(clave: str) -> str:
    """La clave sin el número de cuenta completo, para lo que se imprime (logs, CI): `t:nequi|…2233`."""
    if clave.startswith("t:") and "|" in clave:
        cabeza, _, numero = clave.rpartition("|")
        return f"{cabeza}|…{numero[-4:]}"
    return clave


def clave_de_tipo(tipo: Tipo) -> str | None:
    if tipo.kind == CONTRA_ENTREGA:
        return CLAVE_CONTRA
    if tipo.kind == TRANSFERENCIA:
        return _clave_transferencia(tipo.config)
    if tipo.kind == PAGO_EN_LINEA:
        return f"o:{tipo.config.get('cuenta_id')}"
    return None


def _cuenta_de_cobranza(cobranza: dict[str, Any]) -> dict[str, Any] | None:
    banco = str(cobranza.get("pago_banco") or "").strip()
    numero = str(cobranza.get("pago_numero_cuenta") or "").strip() or str(cobranza.get("pago_alias") or "").strip()
    if not numero:
        return None
    return {
        "entity": banco or "Llave",
        "accountType": str(cobranza.get("pago_tipo_cuenta") or "").strip(),
        "accountNumber": numero,
        "holderName": str(cobranza.get("pago_titular") or "").strip(),
        "holderDocument": "",
    }


def _tipo_de_transferencia(cuenta: dict[str, Any], proof: bool, ocr: bool) -> TipoNuevo:
    config = {c: str(cuenta.get(c) or "").strip()[:80] for c in ("entity", "accountType", "accountNumber", "holderName", "holderDocument")}
    config["proof_required"] = bool(proof)
    config["ocr_enabled"] = bool(ocr) and bool(proof)
    return TipoNuevo(_clave_transferencia(cuenta), TRANSFERENCIA, config["entity"], config)


def _encendida(formas: list[dict[str, Any]] | None, metodo: str) -> bool:
    """Sin formas guardadas se deducía: contra entrega siempre; transferencia y pago en línea si tenían con qué."""
    if formas is None:
        return True
    return any(f.get("method") == metodo and f.get("enabled") for f in formas)


def planear(existentes: Sequence[Tipo], agentes: Sequence[AgenteEntrada], cobranza: dict[str, Any] | None) -> Plan:
    plan = Plan()
    claves = {k for t in existentes if (k := clave_de_tipo(t))}
    nuevas: dict[str, TipoNuevo] = {}

    def _agregar(tipo: TipoNuevo) -> None:
        if tipo.clave not in claves and tipo.clave not in nuevas:
            nuevas[tipo.clave] = tipo

    ordenados = sorted(agentes, key=lambda a: a.agent_id)
    for ag in ordenados:  # pagos en línea: por agente, determinista; la primera cuenta queda predeterminada
        if ag.tiene_pagos and ag.cuenta_id:
            _agregar(TipoNuevo(f"o:{ag.cuenta_id}", PAGO_EN_LINEA, "Pago en línea", {"cuenta_id": ag.cuenta_id}))
        elif ag.tiene_pagos:
            plan.avisos.append(
                f"El agente {ag.agent_id} tiene Pagos sin cuenta guardada (cobra con la config del negocio): registra la cuenta "
                "en la sección Pagos de Configuración a mano; cambia la URL del webhook y no se hace sola."
            )
    vistas: dict[str, tuple[bool, bool]] = {}
    for ag in ordenados:  # transferencias: una por cuenta; el primer agente fija comprobante y OCR
        for cuenta in ag.cuentas if ag.tiene_comercio else []:
            tipo = _tipo_de_transferencia(cuenta, ag.proof, ag.ocr)
            previo = vistas.setdefault(tipo.clave, (ag.proof, ag.ocr))
            if previo != (ag.proof, ag.ocr):
                plan.avisos.append(f"La cuenta {clave_visible(tipo.clave)} difiere en comprobante/OCR entre agentes: se usó la del primero.")
            _agregar(tipo)
    informativa = _cuenta_de_cobranza(cobranza) if cobranza else None
    if informativa is not None:
        _agregar(_tipo_de_transferencia(informativa, True, True))
    plan.crear = list(nuevas.values())

    todas = set(claves) | set(nuevas)
    transferencias = sorted(k for k in todas if k.startswith("t:") and not _desactivada(k, existentes))
    linea_defecto = next(
        (k for t in existentes if t.is_default and (k := clave_de_tipo(t))),
        next((k for k in nuevas if k.startswith("o:")), next((k for k in sorted(todas) if k.startswith("o:")), None)),
    )
    por_defecto = {CLAVE_CONTRA, *transferencias, *([linea_defecto] if linea_defecto else [])}
    for ag in ordenados:
        _seleccionar(plan, ag, por_defecto, linea_defecto, existentes)
    return plan


def _desactivada(clave: str, existentes: Sequence[Tipo]) -> bool:
    return any(clave_de_tipo(t) == clave and not t.enabled for t in existentes)


def _seleccionar(plan: Plan, ag: AgenteEntrada, por_defecto: set[str], linea_defecto: str | None, existentes: Sequence[Tipo]) -> None:
    en_linea = f"o:{ag.cuenta_id}" if ag.tiene_pagos and ag.cuenta_id else linea_defecto
    if not ag.tiene_comercio:
        deseado = {k for k in por_defecto if not k.startswith("o:")} | ({en_linea} if en_linea else set())
        ordenado = [k for k in _orden(deseado)]
    else:
        deseado = set()
        if _encendida(ag.formas, _METODO_CONTRA):
            deseado.add(CLAVE_CONTRA)
        if _encendida(ag.formas, _METODO_TRANSFERENCIA):
            deseado |= {_clave_transferencia(c) for c in ag.cuentas}
        if _encendida(ag.formas, _METODO_LINEA) and en_linea:
            deseado.add(en_linea)
        ordenado = _orden(deseado)
    if not deseado:
        plan.avisos.append(f"El agente {ag.agent_id} quedaría sin formas de pago activas: se deja el valor por defecto.")
        return
    if deseado != por_defecto:
        plan.selecciones[ag.agent_id] = ordenado


def _orden(claves: set[str]) -> list[str]:
    return sorted(claves, key=lambda k: (0 if k == CLAVE_CONTRA else 1 if k.startswith("t:") else 2, k))
