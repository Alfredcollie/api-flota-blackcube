# -*- coding: utf-8 -*-
"""Endurece la base principal de Eventos para el acceso temporal de la API.

No crea usuarios ni cambia contraseñas. Deja las 69 tablas de negocio bajo el
rol existente app_control_eventos, activa RLS en todas y revoca accesos
anónimos/públicos. La tabla de sesiones del servidor nunca se transfiere.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

import psycopg2
from psycopg2 import sql

ROOT = os.path.dirname(os.path.abspath(__file__))
EVENTOS_CONFIG = os.path.join(
    os.path.dirname(ROOT), "Programa de eventos optimizado para Win-Mac 210826", "config_local.json"
)
ROL_APP = "app_control_eventos"
TABLAS_SERVIDOR = {"eventos_sesiones_escritorio"}


def _config_eventos():
    with open(EVENTOS_CONFIG, "r", encoding="utf-8-sig") as fh:
        cfg = json.load(fh)
    return cfg


def _estado(cur):
    cur.execute("""
        SELECT n.nspname, c.relkind, c.relname, pg_get_userbyid(c.relowner), c.relrowsecurity
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname IN ('public') AND c.relkind IN ('r','p','S')
        ORDER BY c.relkind, c.relname
    """)
    objetos = [
        {"esquema": r[0], "tipo": r[1], "nombre": r[2], "dueno": r[3], "rls": bool(r[4])}
        for r in cur.fetchall()
    ]
    cur.execute("""SELECT grantee, table_name, privilege_type FROM information_schema.role_table_grants
                   WHERE table_schema='public' AND grantee IN ('PUBLIC','anon','authenticated') ORDER BY 1,2,3""")
    grants = [list(r) for r in cur.fetchall()]
    return {"objetos": objetos, "grants_publicos": grants}


def main():
    if "--aplicar" not in sys.argv:
        print("SOLO_DIAGNOSTICO: use --aplicar para cambiar la base de Eventos.")
    cfg = _config_eventos()
    conn = psycopg2.connect(
        host=str(cfg.get("supabase_db_host") or "aws-1-us-west-2.pooler.supabase.com"),
        port=int(cfg.get("supabase_db_port") or 6543),
        dbname=str(cfg.get("supabase_db_name") or "postgres"),
        user=str(cfg.get("supabase_db_user") or "postgres.xqhlkmqiwkeldpcxomhb"),
        password=str(cfg.get("supabase_db_password") or ""),
        sslmode="require", connect_timeout=20,
    )
    try:
        cur = conn.cursor()
        antes = _estado(cur)
        conn.rollback()
        tablas = [x for x in antes["objetos"] if x["tipo"] in ("r", "p") and x["nombre"] not in TABLAS_SERVIDOR]
        pendientes = [x["nombre"] for x in tablas if x["dueno"] != ROL_APP]
        sin_rls = [x["nombre"] for x in tablas if not x["rls"]]
        print("TABLAS_NEGOCIO", len(tablas))
        print("TABLAS_A_TRANSFERIR", len(pendientes))
        print("TABLAS_SIN_RLS", len(sin_rls), sin_rls)
        print("GRANTS_PUBLIC_ANON_AUTH", len(antes["grants_publicos"]))
        print("TABLA_SESIONES_EXISTE", any(x["nombre"] in TABLAS_SERVIDOR for x in antes["objetos"]))
        if "--aplicar" not in sys.argv:
            return
        carpeta = os.path.join(ROOT, "respaldos")
        os.makedirs(carpeta, exist_ok=True)
        ruta = os.path.join(carpeta, "seguridad_eventos_db_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".json")
        with open(ruta, "w", encoding="utf-8") as fh:
            json.dump({"fecha": datetime.now().isoformat(timespec="seconds"), "antes": antes}, fh, ensure_ascii=False, indent=2)
        print("RESPALDO", ruta)

        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ROL_APP,))
        if not cur.fetchone():
            raise RuntimeError("No existe el rol " + ROL_APP)
        cur.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(sql.Identifier(ROL_APP)))
        for tabla in pendientes:
            cur.execute(sql.SQL("ALTER TABLE public.{} OWNER TO {}").format(
                sql.Identifier(tabla), sql.Identifier(ROL_APP)))
        cur.execute("""
            SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relkind='S'
              AND pg_get_userbyid(c.relowner) <> %s
        """, (ROL_APP,))
        for (secuencia,) in cur.fetchall():
            cur.execute(sql.SQL("ALTER SEQUENCE public.{} OWNER TO {}").format(
                sql.Identifier(secuencia), sql.Identifier(ROL_APP)))
        # Activar RLS en todas las tablas de negocio (las que ya eran del rol
        # propietario evitan el bloqueo automáticamente).
        for tabla in sin_rls:
            cur.execute(sql.SQL("ALTER TABLE public.{} ENABLE ROW LEVEL SECURITY").format(sql.Identifier(tabla)))
        cur.execute("ALTER TABLE public.eventos_sesiones_escritorio ENABLE ROW LEVEL SECURITY")
        cur.execute("REVOKE ALL ON TABLE public.eventos_sesiones_escritorio FROM app_control_eventos")
        cur.execute("REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM PUBLIC, anon, authenticated")
        cur.execute("REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC, anon, authenticated")
        cur.execute(sql.SQL("GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO CURRENT_USER"))
        cur.execute(sql.SQL("GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO CURRENT_USER"))
        cur.execute(sql.SQL("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO {}").format(sql.Identifier(ROL_APP)))
        for tipo in ("TABLES", "SEQUENCES"):
            cur.execute(sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT ALL ON " + tipo + " TO CURRENT_USER").format(sql.Identifier(ROL_APP)))
            cur.execute(sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE ALL ON " + tipo + " FROM anon, authenticated"))
        conn.commit()
        print("COMMIT_OK")
        despues = _estado(cur)
        negocio = [x for x in despues["objetos"] if x["tipo"] in ("r", "p") and x["nombre"] not in TABLAS_SERVIDOR]
        print("TABLAS_NEGOCIO_DUENO_ROL", sum(1 for x in negocio if x["dueno"] == ROL_APP), "/", len(negocio))
        print("TABLAS_NEGOCIO_CON_RLS", sum(1 for x in negocio if x["rls"]), "/", len(negocio))
        print("GRANTS_PUBLIC_ANON_AUTH_DESPUES", len(despues["grants_publicos"]))
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
