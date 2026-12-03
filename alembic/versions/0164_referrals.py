"""Programa de referidos: códigos, atribuciones y referidos con sus invariantes (HU-REF-03, ADR-0214 §1 y §2, SPEC-55).

Tres tablas de NEGOCIO con `tenant_id not null`, RLS habilitada y FORZADA con la policy `nullif` de 0155 y sin DELETE
para `app_runtime`:

- `referral_codes` (dueño: el referidor): el código de 8 caracteres de un alfabeto sin `0 O 1 I L`, aleatorio y en
  mayúsculas (la aplicación lo normaliza). Único global por `codigo` y a lo sumo un código `activo` por negocio.
- `referral_attributions` (dueño: el vendedor, `solvershub`): lo que el asistente registró de un `customer_id`:
  `vigente | consumida | descartada`. A lo sumo una vigente por cliente. Sin PII.
- `referrals` (dueño: el referidor): el referido y su recompensa. `referido_tenant_id` y `pago_id` van **sin FK**: son
  filas de OTRO negocio y la fila vive en el referidor. `plan_id` sí tiene FK (`plans` es global). Invariantes en el
  esquema: `UNIQUE (referido_tenant_id)` (un negocio se refiere una vez en su vida), `CHECK (tenant_id <>
  referido_tenant_id)`, CHECK de estados, y `en_espera` y `otorgado` exigen los ocho congelados al calificar.

Trigger `BEFORE INSERT` `referrals_nace_atribuido` (un referido nace `atribuido`, sin congelados) y `BEFORE UPDATE` de
inmutabilidad en `referrals` (`referrals_inmutable`): enumera por transición qué columnas
pueden cambiar. Las de operación (`intentos_liberacion`, `ultimo_motivo_espera`, `updated_at`) y `referido_nombre`
(la purga lo anonimiza, ADR-0214 §1) quedan libres en cualquier estado. El trigger NO es `ENABLE ALWAYS`:
`purge_tenant` (0072) depende de `session_replication_role = replica`. `prevent_mutation()` (0067) rechaza DELETE y
TRUNCATE de las tres tablas. Los códigos solo pasan `activo → retirado` y las atribuciones `vigente → consumida | descartada`
(`referral_estado_solo_avanza`).

**Dos excepciones declaradas a las invariantes 1 y 8 (ADR-0214 §1):** los índices únicos globales `codigo` y
`referido_tenant_id` no empiezan por `tenant_id` (son reglas entre negocios; precedente: 0158), y las tres tablas no
llevan `deleted_at` (`estado` hace de baja lógica; `purge_tenant` las borra igual, las descubre por `tenant_id`).

Cinco funciones `SECURITY DEFINER` de solo lectura (ADR-0012, patrón de 0033 y 0162; excepción declarada a su
disparador de revisión en ADR-0214 §2): devuelven **solo ids, tenants o una suma**, con `REVOKE ALL FROM PUBLIC` y
`GRANT EXECUTE` solo a `app_runtime`. El contenido se lee después bajo `tenant_scope` del dueño de cada fila:

- `referral_resolve_code(p_codigo)` → `tenant_id` del referidor si el código está activo, o null.
- `referral_del_negocio(p_referido_tenant_id)` → `(id, tenant_id)` del referido, o ninguna fila.
- `referral_trabajo_pendiente(p_ahora, p_atribuido_antes_de, p_limit)` → `(id, tenant_id, motivo)` para el cron, con
  los cuatro motivos del ADR: `espera_vencida`, `regalo_pendiente`, `atribuido_con_pago` y `atribuido_sin_pago`
  (atribuido creado antes de `p_atribuido_antes_de` y sin pago de plan aprobado; el cron lo calcula como
  `ahora - vigencia_pago_dias`, así la configuración no entra en la base). **Cambio frente al texto de ADR-0214 §2**
  (suma el parámetro `p_atribuido_antes_de`): hay que enmendar el ADR. Sale primero lo que más urge (el orden de los
  motivos) y dentro de cada motivo lo más viejo, para que lo que no avanza no deje sin salir lo que sí. **Pendiente
  para HU-REF-09:** la función no filtra `revertido_en` (la columna llega con ella, que la reemplaza con
  `CREATE OR REPLACE`, misma firma) y la aplicación vuelve a comprobar el pago bajo scope.
- `referral_bandeja(p_estado, p_tenant, p_cursor_ts, p_cursor_id, p_limit)` → `(id, tenant_id, created_at, estado)`
  para el master, paginada por `(created_at, id)` descendente.
- `referral_creditos_otorgados_mes(p_desde)` → la suma de `recompensa_referidor + recompensa_referido` de los
  `otorgado` desde `p_desde` (tope del programa). Solo un número.

**Rollback con datos:** el `downgrade` se niega si hay referidos `otorgado` (sus abonos `referral:<id>:*` en
`credit_grants` no se borran y quedarían sin dueño), como 0161 con las bonificaciones.

Como `app_runtime` es el rol de TODAS las peticiones, el «solo master» de la bandeja lo pone la aplicación (igual que
`feedback_bandeja`). Las migraciones corren con un dueño `BYPASSRLS` (0148): la RLS forzada no afecta a las funciones.

Aditiva: tablas y funciones nuevas y vacías; solo la FK a `plans` toma un lock breve sobre esa tabla (cubierto por
`lock_timeout`); no toca `credit_grants` (0161) ni
`subscription_payments` (su `revertido_en` es de HU-REF-09). **Rollback:** primero el código anterior (o el programa
apagado), después el `downgrade`, que borra las tablas con sus referidos.

**Numeración:** 0164, después de `0163_feedback_pendientes` (la 0162 y la 0163 son de SPEC-54).

Revision ID: 0164
Revises: 0163
Create Date: 2026-11-28
"""

from __future__ import annotations

from alembic import op

revision = "0164"
down_revision = "0163"
branch_labels = None
depends_on = None

_RLS = "nullif(current_setting('app.tenant_id', true), '')::uuid"
_TABLAS = ("referral_codes", "referral_attributions", "referrals")
_RESOLVE = "referral_resolve_code(text)"
_DEL_NEGOCIO = "referral_del_negocio(uuid)"
_PENDIENTE = "referral_trabajo_pendiente(timestamptz, timestamptz, integer)"
_BANDEJA = "referral_bandeja(text, uuid, timestamptz, uuid, integer)"
_CREDITOS_MES = "referral_creditos_otorgados_mes(timestamptz)"
# Alfabeto sin 0 O 1 I L: 31 símbolos, 31^8 ≈ 2^39,6.
_CODIGO = "'^[ABCDEFGHJKMNPQRSTUVWXYZ2-9]{8}$'"


def _tablas() -> None:
    op.execute(
        f"""
        CREATE TABLE referral_codes (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          codigo text NOT NULL,
          estado text NOT NULL DEFAULT 'activo',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT ck_referral_codes_codigo CHECK (codigo ~ {_CODIGO}),
          CONSTRAINT ck_referral_codes_estado CHECK (estado IN ('activo', 'retirado'))
        );
        -- Excepción declarada (ADR-0214 §1): único GLOBAL, no empieza por tenant_id.
        CREATE UNIQUE INDEX uq_referral_codes_codigo ON referral_codes (codigo);
        CREATE UNIQUE INDEX uq_referral_codes_activo ON referral_codes (tenant_id) WHERE estado = 'activo';
        CREATE INDEX ix_referral_codes_tenant_creado ON referral_codes (tenant_id, created_at);

        CREATE TABLE referral_attributions (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          customer_id uuid NOT NULL,
          conversation_id uuid NOT NULL,
          codigo text NOT NULL,
          referidor_tenant_id uuid NOT NULL,
          estado text NOT NULL DEFAULT 'vigente',
          vence_en timestamptz NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT ck_referral_attributions_codigo CHECK (codigo ~ {_CODIGO}),
          CONSTRAINT ck_referral_attributions_estado CHECK (estado IN ('vigente', 'consumida', 'descartada'))
        );
        CREATE UNIQUE INDEX uq_referral_attributions_vigente
          ON referral_attributions (tenant_id, customer_id) WHERE estado = 'vigente';
        CREATE INDEX ix_referral_attributions_tenant_vence ON referral_attributions (tenant_id, estado, vence_en);

        CREATE TABLE referrals (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          referido_tenant_id uuid NOT NULL,
          referido_nombre text NOT NULL,
          alta_referencia text NOT NULL,
          via text NOT NULL,
          codigo text NOT NULL,
          estado text NOT NULL DEFAULT 'atribuido',
          motivo_codigo text,
          motivo_publico text,
          pago_id uuid,
          plan_id text REFERENCES plans (id),
          recompensa_referidor integer,
          recompensa_referido integer,
          espera_dias integer,
          config_version integer,
          calificado_en timestamptz,
          libera_en timestamptz,
          otorgado_en timestamptz,
          anulado_en timestamptz,
          regalo_referido_estado text,
          intentos_liberacion integer NOT NULL DEFAULT 0,
          ultimo_motivo_espera text,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          -- Un negocio se refiere una vez en su vida. Excepción declarada (ADR-0214 §1): global, sin tenant_id.
          CONSTRAINT uq_referrals_referido_tenant UNIQUE (referido_tenant_id),
          CONSTRAINT ck_referrals_autorreferido CHECK (tenant_id <> referido_tenant_id),
          CONSTRAINT ck_referrals_codigo CHECK (codigo ~ {_CODIGO}),
          CONSTRAINT ck_referrals_via CHECK (via IN ('asistente', 'revision', 'manual')),
          CONSTRAINT ck_referrals_estado CHECK (
            estado IN ('atribuido', 'en_espera', 'otorgado', 'anulado', 'rechazado')
          ),
          CONSTRAINT ck_referrals_nombre CHECK (length(referido_nombre) <= 200),
          CONSTRAINT ck_referrals_alta_referencia CHECK (length(alta_referencia) BETWEEN 1 AND 200),
          CONSTRAINT ck_referrals_motivo CHECK (
            (motivo_codigo IS NULL OR length(motivo_codigo) BETWEEN 1 AND 80)
            AND (motivo_publico IS NULL OR length(motivo_publico) <= 300)
          ),
          CONSTRAINT ck_referrals_regalo_estado CHECK (
            regalo_referido_estado IS NULL OR regalo_referido_estado IN ('pendiente', 'entregado', 'omitido')
          ),
          CONSTRAINT ck_referrals_recompensas CHECK (
            (recompensa_referidor IS NULL OR recompensa_referidor > 0)
            AND (recompensa_referido IS NULL OR recompensa_referido > 0)
            AND (espera_dias IS NULL OR espera_dias >= 0)
            AND intentos_liberacion >= 0
          ),
          -- `IS NOT NULL` explícito: con NULL la comparación da NULL y el CHECK la dejaría pasar.
          CONSTRAINT ck_referrals_congelados CHECK (
            estado NOT IN ('en_espera', 'otorgado')
            OR (pago_id IS NOT NULL AND plan_id IS NOT NULL AND recompensa_referidor IS NOT NULL
                AND recompensa_referido IS NOT NULL AND espera_dias IS NOT NULL AND config_version IS NOT NULL
                AND calificado_en IS NOT NULL AND libera_en IS NOT NULL)
          ),
          CONSTRAINT ck_referrals_otorgado CHECK (
            (estado = 'otorgado' AND otorgado_en IS NOT NULL AND regalo_referido_estado IS NOT NULL)
            OR (estado <> 'otorgado' AND otorgado_en IS NULL AND regalo_referido_estado IS NULL)
          ),
          CONSTRAINT ck_referrals_anulado CHECK (
            (estado = 'anulado' AND anulado_en IS NOT NULL AND motivo_codigo IS NOT NULL)
            OR (estado <> 'anulado' AND anulado_en IS NULL)
          ),
          CONSTRAINT ck_referrals_rechazado CHECK (estado <> 'rechazado' OR motivo_codigo IS NOT NULL)
        );
        CREATE INDEX ix_referrals_tenant_creado ON referrals (tenant_id, created_at, id);
        -- Las funciones definer recorren todos los negocios sin tenant: bandeja y trabajo del cron.
        CREATE INDEX ix_referrals_bandeja ON referrals (estado, created_at, id);
        CREATE INDEX ix_referrals_espera ON referrals (libera_en) WHERE estado = 'en_espera';
        CREATE INDEX ix_referrals_regalo_pendiente ON referrals (otorgado_en)
          WHERE estado = 'otorgado' AND regalo_referido_estado = 'pendiente';
        CREATE INDEX ix_referrals_atribuido ON referrals (created_at) WHERE estado = 'atribuido';
        CREATE INDEX ix_referrals_otorgado_mes ON referrals (otorgado_en) WHERE estado = 'otorgado';
        """
    )


def _inmutabilidad() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION referrals_inmutable()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            -- Siempre libres: operación y el nombre (la purga lo anonimiza).
            v_libres constant text[] := ARRAY['intentos_liberacion', 'ultimo_motivo_espera', 'updated_at', 'referido_nombre'];
            v_congelados constant text[] := ARRAY['pago_id', 'plan_id', 'recompensa_referidor', 'recompensa_referido',
                                                  'espera_dias', 'config_version', 'calificado_en', 'libera_en'];
            v_cierre constant text[] := ARRAY['estado', 'motivo_codigo', 'motivo_publico', 'anulado_en'];
            v_permitido text[];
            v_cambian text[];
        BEGIN
            SELECT coalesce(array_agg(n.key), ARRAY[]::text[]) INTO v_cambian
            FROM jsonb_each(to_jsonb(NEW)) n
            JOIN jsonb_each(to_jsonb(OLD)) o ON o.key = n.key
            WHERE n.value IS DISTINCT FROM o.value AND NOT (n.key = ANY (v_libres));

            v_permitido := CASE OLD.estado || '>' || NEW.estado
                WHEN 'atribuido>atribuido' THEN ARRAY[]::text[]
                WHEN 'atribuido>en_espera' THEN ARRAY['estado'] || v_congelados
                WHEN 'atribuido>anulado' THEN v_cierre
                WHEN 'atribuido>rechazado' THEN v_cierre
                WHEN 'en_espera>en_espera' THEN ARRAY[]::text[]
                WHEN 'en_espera>otorgado' THEN ARRAY['estado', 'otorgado_en', 'regalo_referido_estado']
                WHEN 'en_espera>anulado' THEN v_cierre
                WHEN 'otorgado>otorgado' THEN ARRAY['regalo_referido_estado']
                WHEN 'anulado>anulado' THEN ARRAY[]::text[]
                WHEN 'rechazado>rechazado' THEN ARRAY[]::text[]
                ELSE NULL
            END;
            IF v_permitido IS NULL THEN
                RAISE EXCEPTION 'referrals: la transición % -> % del referido % no existe', OLD.estado, NEW.estado, OLD.id
                    USING ERRCODE = 'check_violation';
            END IF;
            IF NOT (v_cambian <@ v_permitido) THEN
                RAISE EXCEPTION 'referrals: el referido % (%) no admite cambiar %', OLD.id, OLD.estado, v_cambian
                    USING ERRCODE = 'check_violation';
            END IF;
            -- Se entra a `otorgado` con el regalo del referido `pendiente`: las transacciones B y C lo cierran (ADR-0214 §6).
            IF OLD.estado = 'en_espera' AND NEW.estado = 'otorgado' AND NEW.regalo_referido_estado IS DISTINCT FROM 'pendiente' THEN
                RAISE EXCEPTION 'referrals: el referido % debe otorgarse con el regalo pendiente', OLD.id
                    USING ERRCODE = 'check_violation';
            END IF;
            -- El regalo del referido solo avanza de pendiente a entregado u omitido.
            IF OLD.estado = 'otorgado' AND NEW.regalo_referido_estado IS DISTINCT FROM OLD.regalo_referido_estado
               AND NOT (OLD.regalo_referido_estado = 'pendiente' AND NEW.regalo_referido_estado IN ('entregado', 'omitido')) THEN
                RAISE EXCEPTION 'referrals: el regalo del referido % no puede pasar de % a %',
                    OLD.id, OLD.regalo_referido_estado, NEW.regalo_referido_estado
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$;

        -- Un referido NACE `atribuido` (ADR-0214 §5): sin congelados ni resultado. Cierra el INSERT directo de la app.
        CREATE OR REPLACE FUNCTION referrals_nace_atribuido()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.estado <> 'atribuido' OR NEW.intentos_liberacion <> 0 OR NEW.motivo_codigo IS NOT NULL
               OR NEW.pago_id IS NOT NULL OR NEW.plan_id IS NOT NULL OR NEW.recompensa_referidor IS NOT NULL
               OR NEW.recompensa_referido IS NOT NULL OR NEW.espera_dias IS NOT NULL OR NEW.config_version IS NOT NULL
               OR NEW.calificado_en IS NOT NULL OR NEW.libera_en IS NOT NULL OR NEW.otorgado_en IS NOT NULL
               OR NEW.anulado_en IS NOT NULL OR NEW.regalo_referido_estado IS NOT NULL THEN
                RAISE EXCEPTION 'referrals: un referido nace atribuido y sin congelados ni resultado'
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER referrals_nace_atribuido BEFORE INSERT ON referrals
          FOR EACH ROW EXECUTE FUNCTION referrals_nace_atribuido();

        -- Códigos y atribuciones: solo se retiran o se consumen, nunca vuelven atrás.
        CREATE OR REPLACE FUNCTION referral_estado_solo_avanza()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.estado IS DISTINCT FROM OLD.estado AND NOT (
                (TG_TABLE_NAME = 'referral_codes' AND OLD.estado = 'activo' AND NEW.estado = 'retirado')
                OR (TG_TABLE_NAME = 'referral_attributions' AND OLD.estado = 'vigente'
                    AND NEW.estado IN ('consumida', 'descartada'))
            ) THEN
                RAISE EXCEPTION '%: la transición % -> % no existe', TG_TABLE_NAME, OLD.estado, NEW.estado
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER referral_codes_estado BEFORE UPDATE ON referral_codes
          FOR EACH ROW EXECUTE FUNCTION referral_estado_solo_avanza();
        CREATE TRIGGER referral_attributions_estado BEFORE UPDATE ON referral_attributions
          FOR EACH ROW EXECUTE FUNCTION referral_estado_solo_avanza();

        CREATE TRIGGER referrals_inmutable BEFORE UPDATE ON referrals
          FOR EACH ROW EXECUTE FUNCTION referrals_inmutable();
        CREATE TRIGGER referrals_sin_borrar BEFORE DELETE ON referrals
          FOR EACH ROW EXECUTE FUNCTION prevent_mutation();
        CREATE TRIGGER referrals_sin_vaciar BEFORE TRUNCATE ON referrals
          FOR EACH STATEMENT EXECUTE FUNCTION prevent_mutation();
        CREATE TRIGGER referral_codes_sin_borrar BEFORE DELETE ON referral_codes
          FOR EACH ROW EXECUTE FUNCTION prevent_mutation();
        CREATE TRIGGER referral_codes_sin_vaciar BEFORE TRUNCATE ON referral_codes
          FOR EACH STATEMENT EXECUTE FUNCTION prevent_mutation();
        CREATE TRIGGER referral_attributions_sin_borrar BEFORE DELETE ON referral_attributions
          FOR EACH ROW EXECUTE FUNCTION prevent_mutation();
        CREATE TRIGGER referral_attributions_sin_vaciar BEFORE TRUNCATE ON referral_attributions
          FOR EACH STATEMENT EXECUTE FUNCTION prevent_mutation();
        """
    )


def _rls(tabla: str, permisos: str) -> None:
    op.execute(f"ALTER TABLE {tabla} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {tabla} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {tabla}_tenant_isolation ON {tabla} "
        f"USING (tenant_id = {_RLS}) WITH CHECK (tenant_id = {_RLS})"
    )
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                REVOKE ALL ON {tabla} FROM app_runtime;
                GRANT {permisos} ON {tabla} TO app_runtime;
            END IF;
        END $do$;
        """
    )


def _funciones() -> None:
    op.execute(
        f"""
        -- Referidor de un código activo, o null. Solo el id: nombre y datos se leen bajo `tenant_scope`.
        CREATE OR REPLACE FUNCTION referral_resolve_code(p_codigo text)
        RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            SELECT c.tenant_id FROM public.referral_codes c WHERE c.codigo = p_codigo AND c.estado = 'activo';
        $$;

        -- Fila de referido de un negocio (o ninguna): los handlers de pago y reversa salen en O(1) si no es referido.
        CREATE OR REPLACE FUNCTION referral_del_negocio(p_referido_tenant_id uuid)
        RETURNS TABLE(id uuid, tenant_id uuid)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            SELECT r.id, r.tenant_id FROM public.referrals r WHERE r.referido_tenant_id = p_referido_tenant_id;
        $$;

        -- Trabajo del cron (solo ids y motivo). Ver el docstring de la migración: sin `revertido_en` todavía.
        -- `prioridad` pone primero lo que más urge; dentro de cada motivo, lo más viejo.
        CREATE OR REPLACE FUNCTION referral_trabajo_pendiente(
            p_ahora timestamptz, p_atribuido_antes_de timestamptz, p_limit integer
        )
        RETURNS TABLE(id uuid, tenant_id uuid, motivo text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            SELECT t.id, t.tenant_id, t.motivo
            FROM (
                SELECT r.id, r.tenant_id, 'espera_vencida'::text AS motivo, 1 AS prioridad, r.libera_en AS orden
                FROM public.referrals r
                WHERE r.estado = 'en_espera' AND r.libera_en <= p_ahora
                UNION ALL
                SELECT r.id, r.tenant_id, 'regalo_pendiente'::text, 2, r.otorgado_en
                FROM public.referrals r
                WHERE r.estado = 'otorgado' AND r.regalo_referido_estado = 'pendiente'
                UNION ALL
                SELECT r.id, r.tenant_id, 'atribuido_con_pago'::text, 3, r.created_at
                FROM public.referrals r
                WHERE r.estado = 'atribuido'
                  AND EXISTS (
                      SELECT 1 FROM public.subscription_payments p
                      WHERE p.tenant_id = r.referido_tenant_id AND p.concepto = 'plan' AND p.status = 'aprobado'
                        AND p.amount_cop > 0 AND p.deleted_at IS NULL
                  )
                UNION ALL
                SELECT r.id, r.tenant_id, 'atribuido_sin_pago'::text, 4, r.created_at
                FROM public.referrals r
                WHERE r.estado = 'atribuido' AND r.created_at < p_atribuido_antes_de
                  AND NOT EXISTS (
                      SELECT 1 FROM public.subscription_payments p
                      WHERE p.tenant_id = r.referido_tenant_id AND p.concepto = 'plan' AND p.status = 'aprobado'
                        AND p.amount_cop > 0 AND p.deleted_at IS NULL
                  )
            ) t
            ORDER BY t.prioridad, t.orden, t.id
            LIMIT least(greatest(coalesce(p_limit, 100), 1), 500);
        $$;

        -- Bandeja del master: SOLO ids, tenant, fecha y estado, paginada por (created_at, id) descendente.
        CREATE OR REPLACE FUNCTION referral_bandeja(
            p_estado text, p_tenant uuid, p_cursor_ts timestamptz, p_cursor_id uuid, p_limit integer
        )
        RETURNS TABLE(id uuid, tenant_id uuid, created_at timestamptz, estado text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            SELECT r.id, r.tenant_id, r.created_at, r.estado
            FROM public.referrals r
            WHERE (p_estado IS NULL OR r.estado = p_estado)
              AND (p_tenant IS NULL OR r.tenant_id = p_tenant)
              AND (p_cursor_ts IS NULL OR (r.created_at, r.id) < (p_cursor_ts, p_cursor_id))
            ORDER BY r.created_at DESC, r.id DESC
            LIMIT least(greatest(coalesce(p_limit, 50), 1), 100);
        $$;

        -- Tope del programa: créditos otorgados desde `p_desde`. Solo un número.
        CREATE OR REPLACE FUNCTION referral_creditos_otorgados_mes(p_desde timestamptz)
        RETURNS bigint
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            SELECT coalesce(sum(r.recompensa_referidor::bigint + r.recompensa_referido::bigint), 0)::bigint
            FROM public.referrals r
            WHERE r.estado = 'otorgado' AND r.otorgado_en >= p_desde;
        $$;

        REVOKE ALL ON FUNCTION {_RESOLVE} FROM PUBLIC;
        REVOKE ALL ON FUNCTION {_DEL_NEGOCIO} FROM PUBLIC;
        REVOKE ALL ON FUNCTION {_PENDIENTE} FROM PUBLIC;
        REVOKE ALL ON FUNCTION {_BANDEJA} FROM PUBLIC;
        REVOKE ALL ON FUNCTION {_CREDITOS_MES} FROM PUBLIC;
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_runtime') THEN
                GRANT EXECUTE ON FUNCTION {_RESOLVE} TO app_runtime;
                GRANT EXECUTE ON FUNCTION {_DEL_NEGOCIO} TO app_runtime;
                GRANT EXECUTE ON FUNCTION {_PENDIENTE} TO app_runtime;
                GRANT EXECUTE ON FUNCTION {_BANDEJA} TO app_runtime;
                GRANT EXECUTE ON FUNCTION {_CREDITOS_MES} TO app_runtime;
            END IF;
        END $do$;
        """
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _tablas()
    _inmutabilidad()
    # Sin DELETE en ninguna. UPDATE por columnas: el id, el negocio, el código y las fechas de alta no se reescriben.
    _rls("referral_codes", "SELECT, INSERT, UPDATE (estado, updated_at)")
    _rls("referral_attributions", "SELECT, INSERT, UPDATE (estado, updated_at)")
    _rls(
        "referrals",
        "SELECT, INSERT, UPDATE (referido_nombre, estado, motivo_codigo, motivo_publico, pago_id, plan_id, "
        "recompensa_referidor, recompensa_referido, espera_dias, config_version, calificado_en, libera_en, "
        "otorgado_en, anulado_en, regalo_referido_estado, intentos_liberacion, ultimo_motivo_espera, updated_at)",
    )
    _funciones()


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        DO $do$
        BEGIN
            IF EXISTS (SELECT 1 FROM referrals WHERE estado = 'otorgado') THEN
                RAISE EXCEPTION '0164: no se puede revertir, hay referidos otorgados (sus abonos referral:<id>:* siguen '
                    'en credit_grants y quedarían sin dueño)';
            END IF;
        END $do$;
        """
    )
    for firma in (_CREDITOS_MES, _BANDEJA, _PENDIENTE, _DEL_NEGOCIO, _RESOLVE):
        op.execute(f"DROP FUNCTION IF EXISTS {firma}")
    for tabla in reversed(_TABLAS):
        op.execute(f"DROP TABLE IF EXISTS {tabla}")
    op.execute("DROP FUNCTION IF EXISTS referrals_inmutable()")
    op.execute("DROP FUNCTION IF EXISTS referrals_nace_atribuido()")
    op.execute("DROP FUNCTION IF EXISTS referral_estado_solo_avanza()")
