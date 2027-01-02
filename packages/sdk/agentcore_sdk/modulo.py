"""El pack: `BaseModule`, su configuración y el manifiesto de su tipo de agente.

`core.mcp.types` reexporta estos mismos objetos: son una sola clase para el core y para todos los packs.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Protocol

from agentcore_contracts import Procedure
from pydantic import BaseModel, ConfigDict, Field, create_model

from agentcore_sdk import plataforma
from agentcore_sdk.herramientas import BaseSkill, ResumenFn, ResumenSupresion

if TYPE_CHECKING:
    # Contratos de ganchos opcionales que siguen en el core (`core.qa.contrato_datos`, `core.qa.contrato_importacion`,
    # `core.primeros_pasos.contrato`, `core.datos_cliente.documento`). Pasan al SDK con el primer pack migrado que los use.
    ContenidoCargado = Any
    ContextoDeImportacion = Any
    ContextoDeNegocio = Any
    DocumentoDelPedido = Any
    EntradaDeEscenario = Any
    FormaDeDatos = Any
    PlantillaDeImportacion = Any
    RegistroDescrito = Any
    RegistroSembrado = Any
    ResultadoDeImportacion = Any
    ResumenDeEscenario = Any


class EscenarioNoDisponible(Exception):
    """El pack no sabe crear ese escenario (o le falta algo); el mensaje es el motivo que ve el tester."""


class Host(Protocol):
    """Donde el pack se registra al activarse. La implementa `core.mcp.host.MCPHost`, que ofrece más; aquí está lo que
    usan los packs que ya migraron al SDK."""

    def register_skill(self, skill: BaseSkill) -> None: ...
    def register_resumen(self, accion: str, fn: ResumenFn) -> None: ...
    def register_procedures(self, procedures: list[Procedure]) -> None: ...
    def register_rotulos(self, rotulos: Mapping[str, str]) -> None: ...


class BasePluginConfig(BaseModel):
    """Base del schema de configuración de un plugin.

    El FormGenerator del admin convierte este modelo en un formulario HTML.
    Los campos SecretStr se cifran con Fernet antes de persistir.
    """


def config_de_agente(
    base: type[BasePluginConfig], campos: tuple[str, ...], nombre: str
) -> type[BasePluginConfig]:
    """Esquema de la config de CADA agente (ADR-0190 §3): los `campos` de `base`, con sus tipos, valores por
    defecto y descripciones. Los nombres son los mismos para que `load_config(..., agent_id)` pise los del negocio
    y el resultado siga validando contra `base`."""
    faltan = [c for c in campos if c not in base.model_fields]
    if faltan:
        raise ValueError(f"{nombre}: campos que no existen en {base.__name__}: {', '.join(faltan)}")
    definiciones: dict[str, Any] = {c: (base.model_fields[c].annotation, base.model_fields[c]) for c in campos}
    return create_model(nombre, __base__=BasePluginConfig, **definiciones)


class PackProfileEdit(BaseModel):
    """Cómo se edita un perfil: `kind` es una cadena abierta que el cliente reconoce o ignora."""

    model_config = ConfigDict(extra="forbid")

    kind: str
    ref_id: str


class PackProfile(BaseModel):
    """Perfil que un pack tiene de un colaborador (ADR-0176), para mostrarlo en Equipo.

    `resumen` es un objeto pequeño y plano que el cliente pinta sin interpretar; lo define el pack. El core
    lo descarta (y `edit`) para quien no tiene acceso a ninguna sección del pack."""

    model_config = ConfigDict(extra="forbid")

    pack: str
    role_id: str
    ref_id: str
    etiqueta: str
    resumen: dict[str, Any] | None = None
    edit: PackProfileEdit | None = None


@dataclass(frozen=True)
class ReglasDeSuperficie:
    """Lo que cambia para el agente cuando el chat vive en una página del pack (ADR-0235, HU-TDA-12)."""

    # No se ofrecen ni se ejecutan, las declare quien las declare.
    acciones_cerradas: frozenset[str] = frozenset()
    # Procedimientos que no se pueden empezar por ninguna entrada. El valor es el dato que, si ya está, deja terminar
    # una tarea abierta («ya creó el pedido»); sin él, la tarea se cancela al empezar el turno.
    procedimientos_cerrados: Mapping[str, str] = field(default_factory=dict)
    # Playbook del agente → el que lo reemplaza, aunque el negocio lo haya personalizado.
    playbooks: Mapping[str, str] = field(default_factory=dict)


class BaseModule(ABC):
    """Contrato del plugin. Ciclo de vida: Install -> Detect -> Configure -> Activate -> Run."""

    id: str = ""             # "mod_crm_engine" — debe coincidir con el entry_point
    name: str = ""           # "CRM Engine"
    version: str = "0.1.0"
    description: str = ""
    requires_config: bool = True  # False = se activa sin formulario (ej. plugins internos)
    config_schema: type[BasePluginConfig] | None = None

    # --- Habilidades por agente (ADR-0190 §1 y §3) ---
    # `especialidad`: el pack define un tipo de agente (Ventas, Agenda, Cobranza, Suscripciones).
    # `transversal`: se instala en uno o varios agentes (Pagos en línea, Conocimiento).
    # Vacío: plomería que no se instala en agentes.
    tipo: ClassVar[Literal["especialidad", "transversal", ""]] = ""
    # Esquema de la configuración que es de CADA agente (comportamiento en la conversación). Vive en
    # `pack_installations.config_encrypted` del agente; `config_schema` queda para lo que es del negocio.
    config_agente: ClassVar[type[BasePluginConfig] | None] = None
    # Grupo de cada acción del pack, por lo que hace (ADR-0190 §8): `{nombre_de_la_tool: clave}`. Solo la clave; la
    # etiqueta la pone el panel. Una acción sin grupo cae en `otras`.
    grupos_de_acciones: ClassVar[dict[str, str]] = {}

    @property
    def tipo_de_agente(self) -> AgentTypeManifest | None:
        """Manifiesto del tipo de agente del pack (ADR-0207 §1): `pack_<x>/tipo_de_agente.json`, solo en los packs
        de especialidad. `None` en los demás."""
        return plataforma.actual().tipo_de_agente(self)
    # Dominio de cada procedimiento del pack (SPEC-48, HU-AOS-83): `{id del procedimiento: clave}`.
    # La etiqueta sale de `etiquetas_de_grupos_de_procedimientos` o, si falta, del `display_name` del pack.
    grupos_de_procedimientos: ClassVar[dict[str, str]] = {}
    etiquetas_de_grupos_de_procedimientos: ClassVar[dict[str, str]] = {}

    # Lo que sus acciones dejan hecho, en singular, minúscula y sin tildes («visita», «pedido»). Con la lista de todos los
    # packs el motor reconoce la frase del modelo que repite la confirmación de la acción (`cierre_repetido`).
    objetos_de_cierre: ClassVar[tuple[str, ...]] = ()

    # --- Catálogo de habilidades (HU-FWK-04, SPEC-16) ---
    # Nombre visible al cliente (glosario: "habilidad", no "plugin"/"pack"). Si
    # falta, el catálogo cae a `name`.
    display_name: str = ""
    # Categoría del catálogo (p. ej. "Ventas", "Cobranza", "Agenda").
    category: str = ""
    # Conexiones/tipos que la habilidad necesita para funcionar (ADR-0072), ej.
    # ["whatsapp_meta", "google_calendar"]. Se muestran como requisitos.
    required_connections: ClassVar[list[str]] = []
    # Allowlist de dominios a los que el pack puede salir (ADR-0019/0052). Es la
    # verdad en runtime; debe coincidir con `network` de `[tool.agent_core.plugin]`.
    # El core arma con ella el `context.http` de sus tools (`plugin_manager.scoped_http`).
    network_allowlist: ClassVar[tuple[str, ...]] = ()
    # Plan mínimo en el que está disponible (código de `core/billing/plans.py`),
    # ej. "free" | "basic" | "premium" | "empresarial".
    min_plan: str = "free"
    # Resumen de lo que hace, en una frase por acción (para la tarjeta del catálogo).
    action_summary: ClassVar[list[str]] = []
    # Guía de configuración breve (markdown corto). La guía extensa vive en
    # `TENANTS_ROOT`/playbooks (HU-UX-05).
    setup_guide: str = ""

    # Rutas del panel admin que el plugin aporta (aparecen en el menú lateral al
    # activarse). Claves opcionales (ADR-0061):
    #   - `section` (str): etiqueta de agrupación dentro del grupo del pack
    #     ("General", "Monitoreo", "Seguridad"); se renderiza preservando el orden.
    #   - `master_only` (bool): el item solo lo ve un admin `master`.
    admin_menu: list[dict[str, Any]] = []
    # [{"label": "Leads", "path": "/crm/leads", "section": "General"}]

    # Sub-secciones de permiso que el pack aporta SIN item de menú (p. ej.
    # `pack_calendar:notificaciones`): se pueden otorgar a colaboradores como
    # cualquier sección pero no renderizan una pantalla. Formato: ["<key>", ...].
    section_keys: ClassVar[list[str]] = []

    # Roles de colaborador que el pack aporta al alta de cuentas del panel
    # (ADR-0066). Se ofrecen en `/admin/colaboradores` solo si el pack está
    # activo. El pack recibe el aviso vía `on_collaborator_role` para crear su
    # perfil propio. Formato: [{"id": "gestor", "label": "Gestor de cobranza"}].
    collaborator_roles: list[dict[str, Any]] = []

    async def on_collaborator_role(self, tenant_id: uuid.UUID, admin_id: uuid.UUID, role_id: str) -> None:
        """Hook opcional (ADR-0066): el admin `admin_id` recibió el rol de pack
        `role_id` en `tenant_id`. El pack crea/reconcilia el perfil que lo marca
        como su usuario (ej. perfil `Gestor`). Default: no-op.
        """
        return None

    async def on_collaborator_role_removed(self, tenant_id: uuid.UUID, admin_id: uuid.UUID, role_id: str) -> None:
        """Hook opcional (#870): al admin `admin_id` se le quitó el rol de pack `role_id` en `tenant_id`
        desde Equipo; la cuenta sigue en el negocio como colaborador. El pack da de baja lógica el
        perfil que creó `on_collaborator_role`, sin borrar registros ni asignaciones (volver a darle
        el rol lo revive), e invalida lo que haya cacheado de su rol de acceso. Lo llama el core bajo
        el `tenant_scope` del negocio. Default: no-op.
        """
        return None

    async def on_collaborator_removed(self, tenant_id: uuid.UUID, admin_id: uuid.UUID) -> None:
        """Hook opcional (ADR-0198): la cuenta `admin_id` se dio de baja en `tenant_id`.

        El pack da de baja lógica su perfil (p. ej. el `Gestor` de Cobranza) para que no siga
        apareciendo como asignable, SIN borrar sus registros, carteras ni historial. La cuenta
        puede reactivarse después con `on_collaborator_restored`. Default: no-op.
        """
        return None

    async def on_collaborator_restored(self, tenant_id: uuid.UUID, admin_id: uuid.UUID) -> None:
        """Hook opcional (ADR-0198): la cuenta `admin_id` volvió a estar activa en `tenant_id`.

        El pack revive el perfil que dio de baja en `on_collaborator_removed`, conservando su
        historial y sus asignaciones. Default: no-op.
        """
        return None

    async def collaborator_profiles(
        self, tenant_id: uuid.UUID, admin_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, list[PackProfile]]:
        """Hook opcional (ADR-0176): los perfiles que este pack tiene de los colaboradores `admin_ids`
        del negocio `tenant_id`, para mostrarlos en Equipo. Es POR LOTE (una consulta por pack y por
        página, nunca una por colaborador), de solo lectura y bajo el `tenant_scope` del negocio; el core
        lo llama con un tope de 1 s y, si falla o se pasa, el listado sale sin los perfiles de este pack.
        Default: `{}` (el pack no aporta perfiles)."""
        return {}

    async def rol_de_acceso(self, tenant_id: uuid.UUID, admin_id: uuid.UUID) -> str | None:
        """Hook opcional (ADR-0174): el rol de ACCESO con el que esta cuenta cae bajo la política de
        equipos del negocio cuando el pack la trata distinto de un colaborador cualquiera (p. ej.
        `"gestor"`, el perfil de campo de cobranza). El core lo llama bajo el `tenant_scope` del
        negocio con un timeout corto; el pack filtra por `tenant_id` y no escribe nada.
        Default: None (sin rol propio: la cuenta es `colaborador`).
        """
        return None

    async def hereda_lectura(self, tenant_id: uuid.UUID, admin_id: uuid.UUID) -> bool:
        """Hook opcional (ADR-0241): si esta cuenta, colaboradora del negocio, hereda la lectura de las secciones
        de este pack por su rol. `False` cuando el pack le da su propia entrada con alcance propio (p. ej. el perfil de
        campo de cobranza): en el panel solo ve lo que el dueño le otorgue de forma explícita. El core lo llama bajo el
        `tenant_scope` del negocio con un timeout corto; el pack filtra por `tenant_id` y no escribe nada.
        Default: True."""
        return True

    async def suprimir_titular(self, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> ResumenSupresion:
        """Hook opcional (ADR-0164, HU-INMO-09): anonimiza o borra los datos personales del titular `customer_id`
        que este pack guarda. El core lo llama bajo el `tenant_scope` del negocio, en su propia transacción; el
        pack filtra por `tenant_id`, es idempotente y devuelve qué tocó (tablas y conteos, nunca datos). Un pack
        que falla no deshace a los demás. Default: no hace nada (el pack no guarda datos personales)."""
        return ResumenSupresion()

    async def requisitos_del_checkout(self) -> frozenset[str]:
        """Hook opcional (ADR-0235 §11): claves del perfil que hay que pedirle a quien compra en la tienda para poder emitir
        su factura (`tipo_documento`, `id_document`, `email`). Corre bajo el `tenant_scope` del negocio y no escribe.
        Default: ninguna."""
        return frozenset()

    # Páginas propias del pack donde vive el chat web y que cambian lo que el agente puede hacer (ADR-0235, HU-TDA-12).
    superficies_de_chat: ClassVar[tuple[str, ...]] = ()

    async def origen_de_superficie(self, nombre: str, referencia: str) -> str | None:
        """Hook opcional: el origen (`https://…`) de la página `referencia` si es de este negocio. Corre bajo su
        `tenant_scope` y no escribe. Un fallo se propaga: la petición falla y se repite, no se abre el otro chat.
        Default: ninguno."""
        return None

    async def reglas_de_superficie(self, nombre: str) -> ReglasDeSuperficie | None:
        """Hook opcional: qué cambia para el agente en esa página, o `None` si hoy no cambia nada. Corre bajo el
        `tenant_scope` del negocio, una vez por turno, y no escribe. Si no puede comprobarlo responde las reglas, no
        `None`: lo que cierran no se abre por un fallo. Default: `None`."""
        return None

    async def documento_del_pedido(self, order_id: uuid.UUID, *, enlace_s: int | None = None) -> DocumentoDelPedido | None:
        """Hook opcional (ADR-0235 §11): la factura de un pedido, para quien lo compró en la tienda. Corre bajo el
        `tenant_scope` del negocio, filtra por negocio y pedido, y no escribe. Default: ninguna."""
        return None

    async def seed_data(self, tenant_id: uuid.UUID, data: dict[str, Any]) -> list[str]:
        """Hook opcional de seed (ADR-0083, issue #154): importa `data` a la BD
        del tenant de forma idempotente. El CLI/onboarding lo invoca para CADA
        pack habilitado que tenga un archivo `TENANTS_ROOT/<slug>/<plugin_id>.json`.
        Default: no-op.
        """
        return []

    async def contenido_cargado(self, tenant_id: uuid.UUID) -> ContenidoCargado | None:
        """Hook opcional (HU-SH-06, ADR-0124): cuánto contenido propio cargó el negocio en
        esta habilidad (catálogo, servicios, cartera), para el paso «catálogo o servicios» de
        los primeros pasos. El core lo llama solo si la habilidad está habilitada, bajo el
        `tenant_scope` del negocio; el pack filtra igual por `tenant_id` y no escribe nada.
        Default: None (la habilidad no aporta contenido a ese paso).
        """
        return None

    def formas_de_datos_de_prueba(self) -> list[FormaDeDatos]:
        """Hook opcional (HU-QA-10, ADR-0146): los juegos de datos de prueba que este pack sabe
        sembrar para un agente (esquema para validar lo que genera el LLM y datos de respaldo).
        Default: ninguno (el botón del agente queda deshabilitado)."""
        return []

    async def sembrar_datos_de_prueba(
        self, tenant_id: uuid.UUID, modo: str, datos: BaseModel, contexto: ContextoDeNegocio
    ) -> list[RegistroSembrado]:
        """Siembra `datos` (ya validados con el esquema de la forma `modo`) y devuelve los
        registros que creó. Lo que ya existía y se reutilizó no se devuelve: no es de la prueba."""
        raise NotImplementedError

    async def retirar_datos_de_prueba(self, tenant_id: uuid.UUID, registros: list[RegistroSembrado]) -> int:
        """Retira lo sembrado (borrado lógico o desactivación, nunca físico). Devuelve cuántos."""
        raise NotImplementedError

    async def describir_registros(
        self, tenant_id: uuid.UUID, registros: list[RegistroSembrado]
    ) -> list[RegistroDescrito]:
        """Hook opcional (HU-QA-16, ADR-0196): pone en palabras lo que este pack sembró o importó
        (`registros`, de `test_data_records`) para la lista «Lo cargado» del asistente de agentes.

        Es POR LOTE (una consulta por `kind`, nunca una por registro), de solo lectura, bajo el
        `tenant_scope` del negocio y filtrando además por `tenant_id`. El pack elige qué `kind` describe
        (el producto sí; la variante, la cuota o el pago no) y omite lo retirado o lo que no reconoce.
        Default: `[]` (lo de este pack sale solo en el conteo `sin_detalle`)."""
        return []

    def plantillas_de_importacion(self) -> list[PlantillaDeImportacion]:
        """Hook opcional (HU-QA-12, ADR-0180): las plantillas CSV con las que el dueño importa sus
        datos existentes para probar el agente. Default: ninguna (el agente no importa)."""
        return []

    async def importar_filas(
        self,
        tenant_id: uuid.UUID,
        plantilla_id: str,
        filas: list[BaseModel],
        contexto: ContextoDeImportacion,
        *,
        simular: bool,
    ) -> ResultadoDeImportacion:
        """Crea las `filas` (ya validadas con el esquema de la plantilla) y devuelve lo que creó.

        Idempotente: una fila cuya clave ya existe (viva) no se toca y va en `existentes`. Con
        `simular` no escribe nada y devuelve lo mismo que haría. Cada fila se mira acotada al
        `tenant_id`, bajo su `tenant_scope`. Nunca guarda teléfono ni correo."""
        raise NotImplementedError

    async def sembrar_escenario(
        self, tenant_id: uuid.UUID, escenario: str, entrada: EntradaDeEscenario
    ) -> ResumenDeEscenario:
        """Hook opcional (HU-QA-13, adenda de ADR-0135): crea la actividad de un escenario de datos de
        prueba en las tablas del pack (pedidos, suscripciones, cobranza), en el negocio de prueba del
        tester y bajo su `tenant_scope`. Determinista, sin LLM y aditivo: repetirlo crea otro caso.
        Nunca envía mensajes ni cobra. Default: el pack no lo sabe hacer."""
        raise EscenarioNoDisponible(f"La habilidad {self.id} no tiene el escenario {escenario}.")

    def public_routes(self) -> list[Any]:
        """Routers PÚBLICOS del pack (sin sesión de admin), ej. la app de campo.

        El prefijo DEBE empezar por `/api/pack/` (ADR-0057): el core lo añade a la
        allowlist del middleware y el pack autentica cada request con su propia
        identidad. Default: ninguno.
        """
        return []

    def admin_api_routes(self) -> list[Any]:
        """Routers de API ADMIN del pack (ADR-0079), montados en `/api/v1`.

        El prefijo DEBE empezar por `/api/v1/pack/<plugin_id>`. El pack usa las
        dependencias del core (`core.api.deps.require`) para heredar la identidad
        de admin, el `X-Tenant-Id` validado y el RBAC por sección; el core solo
        monta. Default: ninguno.
        """
        return []

    def extra_admin_routers(self) -> list[Any]:
        """Routers admin adicionales del pack (ej. pestañas de Configuración).

        Además del `admin_router` principal, un pack puede aportar routers
        propios que el core incluye al arrancar (ADR-0049). El prefijo DEBE
        empezar por `/admin` para quedar bajo el gate del panel; el core ignora
        (con warning) cualquiera que no lo cumpla. Default: ninguno.
        """
        return []

    def __init__(self) -> None:
        self.config: BasePluginConfig | None = None

    @abstractmethod
    def on_activate(self, host: Host) -> None:
        """Registra skills, guardrails y suscripciones. Llamado al activar el plugin."""

    def on_deactivate(self) -> None:
        """Limpieza opcional al desactivar. El MCPHost retira los registros automáticamente."""


_ID_HABILIDAD = r"^(core:[a-z_]{2,40}|pack_[a-z0-9_]{1,40})$"
_ID_PROCEDIMIENTO = r"^[a-z0-9_]{1,60}\.[a-z0-9_]{1,40}$"


class AgentTypeManifest(BaseModel):
    """Tipo de agente que define un pack de especialidad (ADR-0207 §1, HU-AOS-92). Vive como JSON versionado en el
    pack (`pack_<x>/tipo_de_agente.json`) porque lleva textos de UI; nunca prompts (invariante 3). Las habilidades se
    nombran por id (`pack_payments`, `core:leads`): ningún pack importa a otro (invariante 5).

    El guion del asistente de creación (`preguntas`, `preguntas_retiradas`, `reglas`) se guarda tal cual y lo valida
    `PlantillaAgente` (`core/presets`), la forma que siguen leyendo el editor, el alta y los presets."""

    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^[a-z0-9_]{2,40}$")
    nombre: str = Field(min_length=1, max_length=80)
    descripcion: str = Field(default="", max_length=300)
    seccion: str = Field(default="", max_length=40)
    habilidades_obligatorias: list[Annotated[str, Field(pattern=_ID_HABILIDAD)]] = Field(min_length=1, max_length=10)
    habilidades_opcionales: list[Annotated[str, Field(pattern=_ID_HABILIDAD)]] = Field(default_factory=list, max_length=10)
    # Habilidades transversales (`tipo = "transversal"`: Conocimiento, Pagos, Voz) que se pueden instalar en un agente de
    # este tipo (HU-AOS-94, ADR-0207 adenda). Solo gobierna la compatibilidad (`PUT /agents/{id}/skills/{pack}`) y el
    # catálogo; a diferencia de `habilidades_opcionales`, no alimenta los requisitos del asistente de creación.
    habilidades_transversales: list[Annotated[str, Field(pattern=r"^pack_[a-z0-9_]{1,40}$")]] = Field(
        default_factory=list, max_length=10
    )
    # Acota una habilidad opcional a algunas de sus acciones (HU-AOS-22).
    acciones_opcionales: dict[str, list[str]] = Field(default_factory=dict, max_length=10)
    captar_leads: bool = False
    procedimientos_por_defecto: list[Annotated[str, Field(pattern=_ID_PROCEDIMIENTO)]] = Field(min_length=1, max_length=20)
    playbooks_por_defecto: list[Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]] = Field(
        default_factory=list, max_length=20
    )
    # Ids de secciones del `flow.json` del pack con que nace el agente; vacío = todas. Se declara y se valida contra
    # el `flow.json`; lo consumen HU-AOS-94/95 (revisión del arquitecto de HU-AOS-92).
    flujo_por_defecto: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(default_factory=list, max_length=40)
    datos_de_prueba: str | None = Field(default=None, pattern=_ID_PROCEDIMIENTO)
    preguntas: list[dict[str, Any]] = Field(default_factory=list, max_length=8)
    preguntas_retiradas: list[str] = Field(default_factory=list, max_length=8)
    reglas: list[dict[str, Any]] = Field(default_factory=list, max_length=5)
