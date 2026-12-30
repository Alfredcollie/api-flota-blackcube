# -*- coding: utf-8 -*-
"""Aplica endurecer_permisos_eventos.sql a la base de Eventos.

IMPORTANTE:
- NO se ejecuta automáticamente ni al iniciar la API.
- Sin --aplicar solo muestra el estado actual y no cambia nada.
- Con --aplicar guarda un respaldo del estado en respaldos/ y ejecuta el SQL
  en una sola transacción.
- Requiere EVENTOS_DB_HOST/PORT/NAME/USER/PASSWORD (los mismos de la API).
- Revisar y probar primero en una copia de la base.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

try:
    import psycopg2
except Exception as exc:  # pragma: no cover
    print("Falta psycopg2:", exc)
    raise SystemExit(2)

ROOT = os.path.dirname(os.path.abspath(__file__))
SQL_FILE = os.path.join(ROOT, "endurecer_permisos_eventos.sql")
TABLAS = (
    "usuarios", "configuracion_sistema", "bitacora_auditoria",
    "eventos_sesiones_escritorio", "eventos_login_intentos",
)


def conectar():
    host = os.environ.get("EVENTOS_DB_HOST") or "aws-1-us-west-2.pooler.supabase.com"
    port = int(os.environ.get("EVENTOS_DB_PORT") or 6543)
    dbname = os.environ.get("EVENTOS_DB_NAME") or "postgres"
    user = os.environ.get("EVENTOS_DB_USER") or "postgres.xqhlkmqiwkeldpcxomhb"
    password = os.environ.get("EVENTOS_DB_PASSWORD") or ""
    if not password:
        print("Falta la variable EVENTOS_DB_PASSWORD; no se intentó conectar.")
        raise SystemExit(2)
    return psycopg2.connect(
        host=host, port=port, dbname=dbname, user=user, password=password,
        connect_timeout=12, sslmode="require",
        application_name="endurecer_permisos_eventos",
    )


def estado(cur):
    cur.execute(
        """SELECT c.relname, pg_get_userbyid(c.relowner), c.relrowsecurity,
                  c.relforcerowsecurity
             FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relkind IN ('r','p')
              AND c.relname = ANY(%s) ORDER BY c.relname""",
        (list(TABLAS),),
    )
    tablas = [
        {"tabla": r[0], "dueno": r[1], "rls": bool(r[2]), "rls_forzada": bool(r[3])}
        for r in cur.fetchall()
    ]
    cur.execute(
        """SELECT policyname, tablename, cmd, array_to_string(roles, ',')
             FROM pg_policies
            WHERE schemaname = 'public' AND tablename = ANY(%s)
            ORDER BY tablename, policyname""",
        (list(TABLAS),),
    )
    politicas = [
        {"politica": r[0], "tabla": r[1], "comando": r[2], "roles": r[3]}
        for r in cur.fetchall()
    ]
    return {"tablas": tablas, "politicas": politicas}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--aplicar", action="store_true",
                    help="Aplica la migración (sin esto solo diagnostica).")
    args = ap.parse_args()
    conn = conectar()
    conn.autocommit = True
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT current_user, session_user, "
            "(SELECT rolsuper FROM pg_roles WHERE rolname = current_user)"
        )
        usuario, sesion, superusuario = cur.fetchone()
        print("CONECTADO usuario=%s session=%s superusuario=%s"
              % (usuario, sesion, superusuario))
        antes = estado(cur)
        print("ESTADO_ANTES", json.dumps(antes, ensure_ascii=False))
        if not args.aplicar:
            print("SOLO_DIAGNOSTICO: no se cambió nada. Use --aplicar para ejecutar.")
            return 0
        if not superusuario:
            print("ADVERTENCIA: el usuario conectado no es superusuario; "
                  "la migración podría fallar al cambiar propietarios.")
        carpeta = os.path.join(ROOT, "respaldos")
        os.makedirs(carpeta, exist_ok=True)
        ruta = os.path.join(
            carpeta,
            "seguridad_permisos_eventos_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".json",
        )
        with open(ruta, "w", encoding="utf-8") as fh:
            json.dump({"fecha": datetime.now().isoformat(timespec="seconds"),
                       "antes": antes}, fh, ensure_ascii=False, indent=2)
        print("RESPALDO", ruta)
        with open(SQL_FILE, "r", encoding="utf-8") as fh:
            sql = fh.read()
        try:
            cur.execute(sql)
        except Exception as e:
            try:
                conn.rollback()
            except Exception:
                pass
            primera = (str(e).splitlines() or [""])[0][:300]
            print("ERROR_AL_APLICAR", type(e).__name__, primera)
            return 1
        despues = estado(cur)
        print("ESTADO_DESPUES", json.dumps(despues, ensure_ascii=False))
        print("MIGRACION_APLICADA_OK")
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
