"""Parámetros del programa de referidos (HU-REF-04, ADR-0214 §7).

Viven en `tenants.settings["referidos"]` del vendedor, con el patrón de `core/provisioning/interruptor.py`: `tenants`
es tabla de sistema, solo la escriben el master y el core, y el UPDATE toca únicamente su clave (no pisa lo que otro
proceso escriba en otras claves de `settings`). Cada cambio sube `version` y queda en `audit_log` del vendedor.

Lo que no cambia con la configuración: al calificar un referido se congelan plan, montos, espera y `libera_en`; siguen
vivos el interruptor, los topes y las vigencias. El techo duro `REFERIDOS_MAX_RECOMPENSA` es de entorno: un abono mal
digitado no se corrige, así que la configuración no lo puede superar.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from core.billing.plans import FREE_PLAN_ID, PLANS_BY_ID
from core.config import get_settings
from core.db.models import AuditLog
from core.db.session import get_session
from core.observability.metricas_negocio import PLANES_DE_REFERIDOS
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope

log = get_logger(__name__)

CLAVE = "referidos"
_MAX_MOTIVO = 300
PLANES_CON_RECOMPENSA: tuple[str, ...] = PLANES_DE_REFERIDOS
PROVEEDORES_CONOCIDOS: frozenset[str] = frozenset({"wompi", "asistente", "plataforma"})
_TOPE_DIAS = 3650
_TOPE_CREDITOS = 100_000_000

# Valores por defecto de D-83. `free` no tiene entrada: un plan gratis no genera recompensa.
DEFECTOS: dict[str, Any] = {
    "activo": False,
    "espera_dias": 15,
    "vigencia_atribucion_dias": 90,
    "vigencia_pago_dias": 180,
    "espera_sin_ciclo_max_dias": 90,
    "proveedores_que_califican": ["wompi", "asistente"],
    "referidor_plan_minimo": FREE_PLAN_ID,
    "tope_otorgados_mes_referidor": 5,
    "tope_creditos_mes_referidor": 30_000,
    "tope_creditos_mes_programa": 300_000,
    "recompensas": {
        "basic": {"referidor": 3_000, "referido": 1_500},
        "premium": {"referidor": 7_000, "referido": 3_000},
        "empresarial": {"referidor": 18_000, "referido": 6_000},
    },
}

_ENTEROS: tuple[str, ...] = (
    "espera_dias",
    "vigencia_atribucion_dias",
    "vigencia_pago_dias",
    "espera_sin_ciclo_max_dias",
    "tope_otorgados_mes_referidor",
    "tope_creditos_mes_referidor",
    "tope_creditos_mes_programa",
)
_DIAS: frozenset[str] = frozenset(
    {"espera_dias", "vigencia_atribucion_dias", "vigencia_pago_dias", "espera_sin_ciclo_max_dias"}
)


class ProgramaInvalido(ValueError):
    """La configuración no es válida. `campos` mapea campo → motivo; `codigo` distingue el techo duro."""

    def __init__(self, mensaje: str, campos: dict[str, str] | None = None, codigo: str = "programa_invalido") -> None:
        super().__init__(mensaje)
        self.campos = campos or {}
        self.codigo = codigo


class NoSePuedeEncender(RuntimeError):
    """`credit_grants` no admite `bonificacion`: sin eso el programa no puede abonar."""


def techo_recompensa() -> int:
    return get_settings().referidos_max_recompensa


def _copia_defectos() -> dict[str, Any]:
    return json.loads(json.dumps(DEFECTOS))


def _entero(valor: Any) -> bool:
    return isinstance(valor, int) and not isinstance(valor, bool)


def validar(config: dict[str, Any]) -> dict[str, Any]:
    """Valida una configuración completa y devuelve la normalizada. Toda falla sale junta, no de a una."""
    errores: dict[str, str] = {}
    techo = techo_recompensa()
    sobre_techo = False
    limpia: dict[str, Any] = {"activo": bool(config.get("activo", False))}

    for campo in _ENTEROS:
        valor = config.get(campo)
        maximo = _TOPE_DIAS if campo in _DIAS else _TOPE_CREDITOS
        if not _entero(valor) or not 1 <= valor <= maximo:
            errores[campo] = f"Debe ser un entero entre 1 y {maximo}."
        else:
            limpia[campo] = valor

    proveedores = config.get("proveedores_que_califican")
    if (
        not isinstance(proveedores, list)
        or not proveedores
        or not all(isinstance(p, str) for p in proveedores)
        or not set(proveedores) <= PROVEEDORES_CONOCIDOS
    ):
        errores["proveedores_que_califican"] = (
            f"Una lista no vacía con valores de {sorted(PROVEEDORES_CONOCIDOS)}."
        )
    else:
        limpia["proveedores_que_califican"] = list(dict.fromkeys(proveedores))

    minimo = config.get("referidor_plan_minimo")
    if not isinstance(minimo, str) or minimo not in PLANS_BY_ID:
        errores["referidor_plan_minimo"] = f"Un plan de {sorted(PLANS_BY_ID)}."
    else:
        limpia["referidor_plan_minimo"] = minimo

    recompensas = config.get("recompensas")
    limpias: dict[str, dict[str, int]] = {}
    if not isinstance(recompensas, dict) or set(recompensas) != set(PLANES_CON_RECOMPENSA):
        errores["recompensas"] = f"Exactamente los planes {list(PLANES_CON_RECOMPENSA)}; free no genera recompensa."
    else:
        for plan in PLANES_CON_RECOMPENSA:
            montos = recompensas[plan]
            if not isinstance(montos, dict) or set(montos) != {"referidor", "referido"}:
                errores[f"recompensas.{plan}"] = "Debe traer `referidor` y `referido`."
                continue
            for rol in ("referidor", "referido"):
                monto = montos[rol]
                if not _entero(monto) or monto < 1:
                    errores[f"recompensas.{plan}.{rol}"] = "Debe ser un entero positivo de créditos."
                elif monto > techo:
                    errores[f"recompensas.{plan}.{rol}"] = f"Supera el techo duro de {techo} créditos por abono."
                    sobre_techo = True
            if not any(k.startswith(f"recompensas.{plan}.") or k == f"recompensas.{plan}" for k in errores):
                limpias[plan] = {"referidor": montos["referidor"], "referido": montos["referido"]}
        if limpias:
            limpia["recompensas"] = limpias

    if not errores:
        # El tope no rechaza, pospone (ADR-0214 §6): un abono mayor que el tope dejaría al referido en espera para
        # siempre. El tope del programa suma referidor + referido de un mismo referido.
        mayor_referidor = max(m["referidor"] for m in limpias.values())
        mayor_total = max(m["referidor"] + m["referido"] for m in limpias.values())
        if mayor_referidor > limpia["tope_creditos_mes_referidor"]:
            errores["tope_creditos_mes_referidor"] = "Un solo abono del referidor ya supera este tope mensual."
        if mayor_total > limpia["tope_creditos_mes_programa"]:
            errores["tope_creditos_mes_programa"] = "Un referido (referidor + referido) ya supera este tope del programa."

    if errores:
        if sobre_techo:
            raise ProgramaInvalido(
                f"Un abono supera el techo REFERIDOS_MAX_RECOMPENSA ({techo} créditos). No se cambió nada.",
                errores,
                "recompensa_sobre_techo",
            )
        raise ProgramaInvalido("La configuración del programa no es válida. No se cambió nada.", errores)
    return limpia


def _fusionar(base: dict[str, Any], cambios: dict[str, Any]) -> dict[str, Any]:
    """Los `recompensas` se fusionan por plan y rol; el resto reemplaza. `activo` no se toca desde acá."""
    resultado = json.loads(json.dumps(base))
    for campo, valor in cambios.items():
        if campo == "recompensas" and isinstance(valor, dict):
            for plan, montos in valor.items():
                actual = resultado["recompensas"].setdefault(plan, {})
                actual.update(montos if isinstance(montos, dict) else {})
        else:
            resultado[campo] = valor
    return resultado


def _con_defectos(guardado: dict[str, Any] | None) -> dict[str, Any]:
    config = _fusionar(_copia_defectos(), {k: v for k, v in (guardado or {}).items() if k in DEFECTOS})
    config["version"] = int((guardado or {}).get("version") or 0)
    config["actualizado_por"] = (guardado or {}).get("actualizado_por")
    config["actualizado_en"] = (guardado or {}).get("actualizado_en")
    config["motivo"] = (guardado or {}).get("motivo")
    return config


async def leer(vendedor: uuid.UUID) -> dict[str, Any]:
    """La configuración vigente con los defectos de D-83 para lo que no se guardó. Sin nada guardado: apagado, versión 0."""
    async with get_session() as session:
        fila = (
            await session.execute(
                text("select settings -> :clave from tenants where id = :id and deleted_at is null"),
                {"clave": CLAVE, "id": vendedor},
            )
        ).first()
    if fila is None:
        raise LookupError("El negocio vendedor no existe.")
    guardado = fila[0]
    return _con_defectos(guardado if isinstance(guardado, dict) else None)


async def activo(vendedor: uuid.UUID) -> bool:
    """¿El programa está encendido en ese vendedor? Sin nada guardado, no."""
    try:
        return bool((await leer(vendedor))["activo"])
    except LookupError:
        return False


async def admite_bonificacion() -> bool:
    """¿`ck_credit_grants_tipo` admite `bonificacion`? Lee el catálogo de Postgres: no depende de la versión de la migración."""
    async with get_session() as session:
        definicion = (
            await session.execute(
                text(
                    "select pg_get_constraintdef(c.oid) from pg_constraint c "
                    "where c.conrelid = 'credit_grants'::regclass and c.conname = 'ck_credit_grants_tipo'"
                )
            )
        ).scalar_one_or_none()
    return bool(definicion) and "'bonificacion'" in definicion


async def _guardar(
    vendedor: uuid.UUID,
    cambio: dict[str, Any],
    *,
    por: str,
    motivo: str | None,
    accion: str,
) -> dict[str, Any]:
    """Aplica `cambio` sobre lo vigente, sube `version` y guarda solo la clave `referidos`.

    - La fila del vendedor se bloquea (`for update`): dos cambios a la vez no se pisan la `version`.
    - El UPDATE y la auditoría van en la misma transacción: no hay versión sin rastro.
    - Apagar nunca valida: el interruptor tiene que funcionar aunque lo guardado ya no sea válido (p. ej. tras bajar
      `REFERIDOS_MAX_RECOMPENSA`). Todo lo demás valida el conjunto completo.
    - Un cambio que no cambia nada devuelve lo vigente sin subir la versión."""
    apagando = cambio.get("activo") is False
    async with tenant_scope(vendedor):
        async with get_session() as session:
            fila = (
                await session.execute(
                    text("select settings -> :clave from tenants where id = :id and deleted_at is null for update"),
                    {"clave": CLAVE, "id": vendedor},
                )
            ).first()
            if fila is None:
                raise LookupError("El negocio vendedor no existe.")
            antes = _con_defectos(fila[0] if isinstance(fila[0], dict) else None)
            base = {k: antes[k] for k in DEFECTOS}
            fusion = _fusionar(base, cambio)
            nueva = dict(fusion) if apagando else validar(fusion)
            nueva["activo"] = bool(cambio["activo"]) if "activo" in cambio else antes["activo"]
            cambios = {k: nueva[k] for k in DEFECTOS if nueva[k] != antes[k]}
            if not cambios:
                return antes
            nueva["version"] = antes["version"] + 1
            nueva["actualizado_por"] = (por or "desconocido")[:254]
            nueva["actualizado_en"] = datetime.now(UTC).isoformat()
            nueva["motivo"] = (motivo or "").strip()[:_MAX_MOTIVO] or None
            await session.execute(
                text(
                    "update tenants set settings = coalesce(settings, '{}'::jsonb) "
                    "|| jsonb_build_object(cast(:clave as text), cast(:valor as jsonb)), updated_at = now() "
                    "where id = :id"
                ),
                {"clave": CLAVE, "valor": json.dumps(nueva), "id": vendedor},
            )
            session.add(
                AuditLog(
                    tenant_id=vendedor,
                    actor=nueva["actualizado_por"],
                    action=accion,
                    input={"motivo": nueva["motivo"], "cambios": cambios},
                    output={"version": nueva["version"], "activo": nueva["activo"]},
                )
            )
    log.warning(
        "referidos_programa_cambiado",
        tenant_id=str(vendedor),
        accion=accion,
        version=nueva["version"],
        activo=nueva["activo"],
        campos=sorted(cambios),
    )
    return nueva


async def actualizar(
    vendedor: uuid.UUID, cambios: dict[str, Any], *, por: str, motivo: str | None = None
) -> dict[str, Any]:
    """Cambia parámetros (no el interruptor). Solo se tocan los campos que vienen; valida el conjunto completo."""
    if "activo" in cambios:
        raise ProgramaInvalido("El interruptor se cambia con encender o apagar.", {"activo": "No editable aquí."})
    return await _guardar(vendedor, cambios, por=por, motivo=motivo, accion="referidos_programa_actualizado")


async def fijar_activo(vendedor: uuid.UUID, *, encender: bool, motivo: str, por: str) -> dict[str, Any]:
    """Enciende o apaga el programa. Encender exige que `credit_grants` admita `bonificacion`."""
    if encender and not await admite_bonificacion():
        raise NoSePuedeEncender("`credit_grants` no admite el abono `bonificacion`: aplica la migración 0161 antes.")
    return await _guardar(
        vendedor,
        {"activo": encender},
        por=por,
        motivo=motivo,
        accion="referidos_programa_encendido" if encender else "referidos_programa_apagado",
    )


__all__ = [
    "CLAVE",
    "DEFECTOS",
    "NoSePuedeEncender",
    "ProgramaInvalido",
    "activo",
    "actualizar",
    "admite_bonificacion",
    "fijar_activo",
    "leer",
    "techo_recompensa",
    "validar",
]
