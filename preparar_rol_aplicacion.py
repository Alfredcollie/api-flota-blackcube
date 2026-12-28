# -*- coding: utf-8 -*-
"""Prepara el rol dueño de las tablas públicas que usará el login temporal.

Uso:
    python preparar_rol_aplicacion.py --aplicar

Sin --aplicar solo muestra el estado. El cambio es transaccional: si algo
falla, PostgreSQL revierte todo. Los respaldos del estado anterior se guardan
en la carpeta respaldos/.
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from psycopg2 import sql

from conexion import conectar_db, liberar_conexion


ROL_APP = "flota_app"
# Tablas del servidor que NO deben quedar accesibles a los roles temporales.
TABLAS_SERVIDOR = {"flota_sesiones_escritorio"}


def _estado(cur):
    cur.execute("""
        SELECT c.relname, pg_get_userbyid(c.relowner), c.relrowsecurity
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r','p')
        ORDER BY c.relname
    """)
    tablas = [
        {"nombre": r[0], "dueno": r[1], "rls": bool(r[2])}
        for r in cur.fetchall()
    ]
    cur.execute("""
        SELECT c.relname, pg_get_userbyid(c.relowner)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind = 'S'
        ORDER BY c.relname
    """)
    secuencias = [{"nombre": r[0], "dueno": r[1]} for r in cur.fetchall()]
    cur.execute("SELECT rolname, rolsuper, rolcanlogin, rolbypassrls, rolvaliduntil FROM pg_roles WHERE rolname IN ('postgres', %s) ORDER BY rolname", (ROL_APP,))
    roles = [
        {"nombre": r[0], "super": r[1], "login": r[2], "bypassrls": r[3],
         "hasta": r[4].isoformat() if r[4] else None}
        for r in cur.fetchall()
    ]
    return {"tablas": tablas, "secuencias": secuencias, "roles": roles}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--aplicar", action="store_true", help="Aplica la preparación (sin esto solo muestra el estado).")
    args = ap.parse_args()
    conn = conectar_db(silencioso=True)
    if not conn:
        raise SystemExit("No hay conexión a la base. Revisa las credenciales locales de la API.")
    try:
        cur = conn.cursor()
        antes = _estado(cur)
        conn.rollback()
        pendientes = [
            t["nombre"] for t in antes["tablas"]
            if t["dueno"] != ROL_APP and t["nombre"] not in TABLAS_SERVIDOR
        ]
        print("TABLAS_PUBLIC", len(antes["tablas"]))
        print("RLS_ACTIVO", sum(1 for t in antes["tablas"] if t["rls"]))
        print("TABLAS_A_TRANSFERIR", len(pendientes))
        print("PRIMERAS", pendientes[:10])
        print("ROLES_ACTUALES", antes["roles"])
        if not args.aplicar:
            print("SOLO_DIAGNOSTICO: use --aplicar para preparar la base.")
            return
        if not pendientes:
            print("La base ya estaba preparada.")
            return
        carpeta = os.path.join(os.path.dirname(os.path.abspath(__file__)), "respaldos")
        os.makedirs(carpeta, exist_ok=True)
        ruta = os.path.join(carpeta, "seguridad_rol_aplicacion_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".json")
        with open(ruta, "w", encoding="utf-8") as fh:
            json.dump({"fecha": datetime.now().isoformat(timespec="seconds"), "antes": antes}, fh, ensure_ascii=False, indent=2)
        print("RESPALDO", ruta)

        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ROL_APP,))
        if not cur.fetchone():
            cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(ROL_APP)))
            print("ROL_CREADO", ROL_APP)
        # postgres necesita poder transferir las tablas y luego seguir administrando el esquema.
        cur.execute(sql.SQL("GRANT {} TO CURRENT_USER").format(sql.Identifier(ROL_APP)))
        cur.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(sql.Identifier(ROL_APP)))
        cur.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO CURRENT_USER"))
        for tabla in pendientes:
            cur.execute(sql.SQL("ALTER TABLE public.{} OWNER TO {}").format(
                sql.Identifier(tabla), sql.Identifier(ROL_APP)))
        # Al cambiar el dueño de una tabla, sus secuencias propias suelen pasar
        # con ella. Se revisan también las que hayan quedado sueltas.
        cur.execute("""
            SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relkind='S'
              AND pg_get_userbyid(c.relowner) <> %s
        """, (ROL_APP,))
        for (secuencia,) in cur.fetchall():
            cur.execute(sql.SQL("ALTER SEQUENCE public.{} OWNER TO {}").format(
                sql.Identifier(secuencia), sql.Identifier(ROL_APP)))
        # El API sigue usando el usuario postgres. Se le devuelven explícitamente
        # los privilegios sobre las tablas que ya no le pertenecen.
        cur.execute(sql.SQL("GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO CURRENT_USER"))
        cur.execute(sql.SQL("GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO CURRENT_USER"))
        cur.execute(sql.SQL("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO CURRENT_USER"))
        cur.execute(sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT ALL ON TABLES TO CURRENT_USER").format(sql.Identifier(ROL_APP)))
        cur.execute(sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT ALL ON SEQUENCES TO CURRENT_USER").format(sql.Identifier(ROL_APP)))
        cur.execute(sql.SQL("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO {}").format(sql.Identifier(ROL_APP)))
        conn.commit()
        print("COMMIT_OK")
        despues = _estado(cur)
        print("TABLAS_DUENO_FLOTA_APP", sum(1 for t in despues["tablas"] if t["dueno"] == ROL_APP), "/", len(despues["tablas"]))
        print("SECUENCIAS_DUENO_FLOTA_APP", sum(1 for s in despues["secuencias"] if s["dueno"] == ROL_APP), "/", len(despues["secuencias"]))
        print("RLS_ACTIVO", sum(1 for t in despues["tablas"] if t["rls"]), "/", len(despues["tablas"]))
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        liberar_conexion(conn)


if __name__ == "__main__":
    main()
