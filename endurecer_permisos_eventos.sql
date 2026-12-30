-- Endurecimiento de permisos / RLS para la base de Eventos.
--
-- OBJETIVO
-- Las sesiones temporales del escritorio entran como miembros de
-- app_control_eventos y el cliente hace SET ROLE app_control_eventos. Ese rol
-- es propietario de las tablas, por lo que RLS no le aplica. Esta migración
-- pasa el propietario de las tablas sensibles a CURRENT_USER (postgres) y crea
-- políticas RLS que autorizan según los permisos reales del usuario
-- (usuarios.permisos) usando session_user, que sigue siendo el rol temporal
-- eventos_ses_xxx creado por la API.
--
-- REQUISITOS
-- Ejecutar como postgres (superusuario) en la base de Eventos, p. ej. desde el
-- editor SQL de Supabase o con endurecer_permisos_eventos.py --aplicar.
-- Hacer respaldo antes (el script de Python lo guarda en respaldos/).
-- NO se ejecuta automáticamente. Probar primero en una copia.
--
-- La API (postgres) y service_role no se ven afectados. El código del cliente
-- ya funciona con las políticas porque sigue usando SET ROLE app_control_eventos.
--
-- Idempotente: se puede volver a ejecutar. Todo va en una transacción.

BEGIN;

CREATE OR REPLACE FUNCTION public.eventos_permiso_actual(p_modulo text)
RETURNS boolean
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $fn$
DECLARE
    v_ok boolean := false;
BEGIN
    BEGIN
        SELECT COALESCE(((u.permisos)::jsonb ->> p_modulo)::boolean, false)
          INTO v_ok
          FROM public.eventos_sesiones_escritorio s
          JOIN public.usuarios u ON u.usuario = s.usuario
         WHERE s.rol_bd::text = session_user::text
           AND s.expira_en > now()
           AND u.activo IS TRUE
         LIMIT 1;
    EXCEPTION WHEN others THEN
        v_ok := false;
    END;
    RETURN COALESCE(v_ok, false);
END;
$fn$;

REVOKE ALL ON FUNCTION public.eventos_permiso_actual(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.eventos_permiso_actual(text) TO app_control_eventos;
GRANT USAGE ON SCHEMA public TO app_control_eventos;

-- 1) usuarios: solo con permiso "usuarios"
ALTER TABLE public.usuarios OWNER TO CURRENT_USER;
ALTER TABLE public.usuarios ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.usuarios FROM PUBLIC;
REVOKE ALL ON TABLE public.usuarios FROM app_control_eventos;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.usuarios TO app_control_eventos;
DROP POLICY IF EXISTS usuarios_por_permiso ON public.usuarios;
CREATE POLICY usuarios_por_permiso ON public.usuarios
    FOR ALL TO app_control_eventos
    USING (public.eventos_permiso_actual('usuarios'))
    WITH CHECK (public.eventos_permiso_actual('usuarios'));

-- 2) configuracion_sistema: lectura para todos; escritura con configuracion o bancos
ALTER TABLE public.configuracion_sistema OWNER TO CURRENT_USER;
ALTER TABLE public.configuracion_sistema ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.configuracion_sistema FROM PUBLIC;
REVOKE ALL ON TABLE public.configuracion_sistema FROM app_control_eventos;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.configuracion_sistema TO app_control_eventos;
DROP POLICY IF EXISTS configuracion_sistema_lectura ON public.configuracion_sistema;
CREATE POLICY configuracion_sistema_lectura ON public.configuracion_sistema
    FOR SELECT TO app_control_eventos
    USING (true);
DROP POLICY IF EXISTS configuracion_sistema_escritura ON public.configuracion_sistema;
CREATE POLICY configuracion_sistema_escritura ON public.configuracion_sistema
    FOR ALL TO app_control_eventos
    USING (public.eventos_permiso_actual('configuracion')
           OR public.eventos_permiso_actual('bancos'))
    WITH CHECK (public.eventos_permiso_actual('configuracion')
                OR public.eventos_permiso_actual('bancos'));

-- 3) bitacora_auditoria: insertar siempre; leer solo con permiso "bitacora"
ALTER TABLE public.bitacora_auditoria OWNER TO CURRENT_USER;
ALTER TABLE public.bitacora_auditoria ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.bitacora_auditoria FROM PUBLIC;
REVOKE ALL ON TABLE public.bitacora_auditoria FROM app_control_eventos;
GRANT SELECT, INSERT ON TABLE public.bitacora_auditoria TO app_control_eventos;
DROP POLICY IF EXISTS bitacora_auditoria_lectura ON public.bitacora_auditoria;
CREATE POLICY bitacora_auditoria_lectura ON public.bitacora_auditoria
    FOR SELECT TO app_control_eventos
    USING (public.eventos_permiso_actual('bitacora'));
DROP POLICY IF EXISTS bitacora_auditoria_insertar ON public.bitacora_auditoria;
CREATE POLICY bitacora_auditoria_insertar ON public.bitacora_auditoria
    FOR INSERT TO app_control_eventos
    WITH CHECK (true);

-- 4) Revocar tablas del servidor (sesiones e intentos) al rol de la app
DO $srv$
BEGIN
    IF to_regclass('public.eventos_sesiones_escritorio') IS NOT NULL THEN
        EXECUTE 'ALTER TABLE public.eventos_sesiones_escritorio OWNER TO CURRENT_USER';
        EXECUTE 'REVOKE ALL ON TABLE public.eventos_sesiones_escritorio FROM app_control_eventos';
    END IF;
    IF to_regclass('public.eventos_login_intentos') IS NOT NULL THEN
        EXECUTE 'ALTER TABLE public.eventos_login_intentos OWNER TO CURRENT_USER';
        EXECUTE 'REVOKE ALL ON TABLE public.eventos_login_intentos FROM app_control_eventos';
    END IF;
END;
$srv$;

-- 5) Revocar PUBLIC/anon/authenticated en las tablas tratadas (si existen)
DO $roles$
DECLARE
    t text;
    r text;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'usuarios', 'configuracion_sistema', 'bitacora_auditoria',
        'eventos_sesiones_escritorio', 'eventos_login_intentos'
    ] LOOP
        IF to_regclass('public.' || t) IS NULL THEN
            CONTINUE;
        END IF;
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC', t);
        FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
                EXECUTE format('REVOKE ALL ON TABLE public.%I FROM %I', t, r);
            END IF;
        END LOOP;
    END LOOP;
END;
$roles$;

-- 6) Secuencias de usuarios y bitacora para INSERT/DELETE desde el escritorio
DO $seqs$
BEGIN
    IF to_regclass('public.usuarios_id_seq') IS NOT NULL THEN
        EXECUTE 'ALTER SEQUENCE public.usuarios_id_seq OWNER TO CURRENT_USER';
        EXECUTE 'GRANT USAGE, SELECT, UPDATE ON SEQUENCE public.usuarios_id_seq TO app_control_eventos';
    END IF;
    IF to_regclass('public.bitacora_auditoria_id_seq') IS NOT NULL THEN
        EXECUTE 'ALTER SEQUENCE public.bitacora_auditoria_id_seq OWNER TO CURRENT_USER';
        EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE public.bitacora_auditoria_id_seq TO app_control_eventos';
    END IF;
END;
$seqs$;

COMMIT;
