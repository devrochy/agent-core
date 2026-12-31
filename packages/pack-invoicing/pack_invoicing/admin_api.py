"""API admin de la configuración de facturación del negocio (ADR-0221 §6, §17 y §20; HU-FAC-01).

- `GET /api/v1/pack/invoicing/settings` — la configuración sin credenciales (solo sus últimos caracteres) y qué falta
  para encenderla.
- `PUT /api/v1/pack/invoicing/settings` — guarda los campos que vienen (un campo ausente conserva el actual); rotar una
  credencial es reenviarla. Encender o apagar la facturación (`enabled`) es **solo de master** hasta que pase HU-QA-23
  (§20): la puerta a producción es que la facturación venga apagada por negocio. «Master» incluye al rol tester
  donde está habilitado (`actua_como_master`), como en el resto de la API.

Permisos: sección `pack_invoicing:config` y, además, propietario del negocio o master, **también para leer** (§17): la
configuración trae el NIT y el correo de facturación. Cada cambio de credenciales, modo, NIT, proveedor o consumidor
final queda en auditoría (los nombres de los campos y, solo de `enabled`, `mode` y `provider`, su valor nuevo; nunca
credenciales, NIT ni correo) y el propietario recibe un aviso cuando cambian credenciales, proveedor, modo o encendido.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from core.api.deps import Principal, es_owner_o_master, require
from core.api.errors import ApiError
from core.security.roles import actua_como_master
from core.shared.audit import record_audit
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from pack_invoicing import emisor, probar
from pack_invoicing.providers import proveedores_disponibles

log = get_logger(__name__)

router = APIRouter(prefix="/api/v1/pack/invoicing", tags=["pack · facturación"])

SECCION_CONFIG = "pack_invoicing:config"
# Valores que se pueden registrar en la auditoría: no identifican a nadie ni son secretos.
VALORES_AUDITABLES = ("enabled", "mode", "provider")


class InvoicingSettings(BaseModel):
    id: uuid.UUID | None
    enabled: bool
    mode: str
    tax_id_type: str | None
    tax_id: str | None
    legal_name: str | None
    tax_regime: str | None
    address: str | None
    billing_email: str | None
    prefix: str
    vat_responsible: bool
    vat_rate: Decimal
    provider: str | None
    # Últimos caracteres de cada credencial guardada; el secreto completo no sale nunca.
    credential_hints: dict[str, str]
    allow_final_consumer: bool
    data_deadline_hours: int
    delivery_message: str | None
    # Qué falta para poder encender la facturación (vacía = lista).
    missing: list[str]
    # Qué documento se emitiría hoy: `comprobante_interno` (sin proveedor) o `factura_electronica`.
    document_kind: str


class InvoicingSettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    mode: str | None = Field(default=None, max_length=20)
    tax_id_type: str | None = Field(default=None, max_length=10)
    tax_id: str | None = Field(default=None, max_length=20)
    legal_name: str | None = Field(default=None, max_length=160)
    tax_regime: str | None = Field(default=None, max_length=80)
    address: str | None = Field(default=None, max_length=240)
    billing_email: str | None = Field(default=None, max_length=320)
    prefix: str | None = Field(default=None, max_length=12)
    vat_responsible: bool | None = None
    vat_rate: Decimal | None = Field(default=None, ge=0, le=100)
    provider: str | None = Field(default=None, max_length=40)
    # Conjunto completo de credenciales (clave → valor). Ausente = conserva las guardadas.
    credentials: dict[str, SecretStr] | None = None
    # Quita el proveedor y sus credenciales: el negocio vuelve al comprobante interno.
    remove_provider: bool = False
    allow_final_consumer: bool | None = None
    data_deadline_hours: int | None = Field(default=None, ge=1, le=720)
    delivery_message: str | None = Field(default=None, max_length=500)


class InvoicingConnectionTestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(max_length=40)
    # Ausente = prueba las credenciales ya guardadas. Nada de esto se guarda.
    credentials: dict[str, SecretStr] | None = None


class InvoicingConnectionTestOut(BaseModel):
    ok: bool
    code: str | None = None


def _tenant(principal: Principal) -> uuid.UUID:
    if principal.tenant_id is None:
        raise ApiError.forbidden("Elige un negocio.")
    return principal.tenant_id


def _solo_propietario(principal: Principal) -> None:
    if not es_owner_o_master(principal):
        raise ApiError.forbidden("Solo el propietario del negocio o un admin de plataforma ve la facturación.")


def _salida(v: emisor.AjustesVista) -> InvoicingSettings:
    return InvoicingSettings(
        id=v.id,
        enabled=v.enabled,
        mode=v.mode,
        tax_id_type=v.tax_id_type,
        tax_id=v.tax_id,
        legal_name=v.legal_name,
        tax_regime=v.tax_regime,
        address=v.address,
        billing_email=v.billing_email,
        prefix=v.prefix,
        vat_responsible=v.vat_responsible,
        vat_rate=v.vat_rate,
        provider=v.provider,
        credential_hints=v.credential_hints,
        allow_final_consumer=v.allow_final_consumer,
        data_deadline_hours=v.data_deadline_hours,
        delivery_message=v.delivery_message,
        missing=list(v.missing),
        document_kind=v.document_kind,
    )


@router.get("/settings", response_model=InvoicingSettings)
async def get_settings_(
    response: Response, principal: Annotated[Principal, Depends(require(SECCION_CONFIG))]
) -> InvoicingSettings:
    # Trae el NIT y el correo de facturación: que ningún proxy ni el navegador lo guarden.
    response.headers["Cache-Control"] = "no-store"
    tid = _tenant(principal)
    _solo_propietario(principal)
    async with tenant_scope(tid):
        return _salida(await emisor.obtener())


@router.put("/settings", response_model=InvoicingSettings)
async def put_settings(
    payload: InvoicingSettingsIn, principal: Annotated[Principal, Depends(require(SECCION_CONFIG, write=True))]
) -> InvoicingSettings:
    tid = _tenant(principal)
    _solo_propietario(principal)
    cambios = payload.model_dump(exclude_unset=True, exclude={"credentials", "remove_provider"})
    if "enabled" in cambios and not actua_como_master(principal.admin):
        # §20: hasta HU-QA-23 solo master enciende o apaga; así la facturación no se activa sola en producción.
        raise ApiError.forbidden("Por ahora solo un admin de plataforma enciende o apaga la facturación.")
    if payload.credentials is not None and payload.remove_provider:
        raise ApiError(422, "conflicting_fields", "No se pueden enviar credenciales y quitar el proveedor a la vez.")
    if cambios.get("provider") is not None and cambios["provider"] not in proveedores_disponibles():
        raise ApiError(422, "invalid_settings", "Revisa los datos de facturación.", details={"fields": {"provider": "no_disponible"}})
    async with tenant_scope(tid):
        try:
            vista, cambiados = await emisor.guardar(
                cambios,
                credenciales=(
                    {k: v.get_secret_value() for k, v in payload.credentials.items()}
                    if payload.credentials is not None
                    else None
                ),
                quitar_proveedor=payload.remove_provider,
            )
        except emisor.AjustesInvalidos as exc:
            raise ApiError(422, "invalid_settings", "Revisa los datos de facturación.", details={"fields": exc.campos}) from None
        except emisor.FaltanDatos as exc:
            raise ApiError(
                409, "missing_data", "Faltan datos para encender la facturación.", details={"missing": exc.faltan}
            ) from None
        if cambiados:
            nuevos = {c: v for c in VALORES_AUDITABLES if c in cambiados and (v := getattr(vista, c)) is not None}
            await record_audit(
                actor=f"admin:{principal.admin.id}",
                action="invoicing_settings_changed",
                input_data={"fields": sorted(cambiados), "new": {k: str(v) for k, v in nuevos.items()}},
            )
            await _avisar_al_propietario(tid, cambiados)
        return _salida(vista)


@router.post("/settings/test-connection", response_model=InvoicingConnectionTestOut)
async def post_probar_conexion(
    payload: InvoicingConnectionTestIn, response: Response, principal: Annotated[Principal, Depends(require(SECCION_CONFIG, write=True))]
) -> InvoicingConnectionTestOut:
    """«Probar conexión»: valida credenciales sin guardar nada, sin consumir número ni crear documentos."""
    response.headers["Cache-Control"] = "no-store"
    tid = _tenant(principal)
    _solo_propietario(principal)
    async with tenant_scope(tid):
        prueba = await probar.probar(
            tid,
            payload.provider,
            {k: v.get_secret_value() for k, v in payload.credentials.items()} if payload.credentials is not None else None,
        )
    if prueba.codigo == probar.CODIGO_LIMITE:
        raise ApiError(429, "rate_limited", "Demasiadas pruebas de conexión; espera un momento.")
    return InvoicingConnectionTestOut(ok=prueba.ok, code=prueba.codigo)


async def _avisar_al_propietario(tenant_id: uuid.UUID, campos: list[str]) -> None:
    """Aviso de que cambiaron credenciales o modo (§17); un fallo del aviso no desdice el cambio."""
    if not set(campos) & {"credentials", "provider", "mode", "enabled"}:
        return
    try:
        from core.notifications.service import notify_standalone
        from core.notifications.spec import NotificationSpec

        await notify_standalone(
            tenant_id,
            NotificationSpec(
                event_key="invoicing.ajustes_cambiados",
                category="cobros",
                severity="info",
                title="Cambió la configuración de facturación",
                body="Se modificó el modo, el proveedor o las credenciales de facturación de tu negocio.",
                dedupe_key=f"invoicing_ajustes:{uuid.uuid4()}",
                data={"kind": "invoicing_ajustes_cambiados", "fields": campos},
            ),
        )
    except Exception:
        log.exception("invoicing_aviso_fallido")
