# -*- coding: utf-8 -*-
"""Registro persistente de intentos fallidos de inicio de sesión.

Se usa en Flota y en Eventos. Nunca guarda contraseñas ni tokens: solo el
usuario intentado, el motivo, la hora, una IP aproximada y el cliente.
"""
from __future__ import annotations

import ipaddress
from typing import Any

from psycopg2 import sql

TABLAS_PERMITIDAS = {"flota_login_intentos", "eventos_login_intentos"}
ROLES_APP_PERMITIDOS = {"flota_app", "app_control_eventos"}


def _ip_cliente(request: Any) -> str:
    # El PRIMER elemento de X-Forwarded-For lo puede escribir el cliente; el
    # último es el que agrega el proxy confiable (Render). Se usa el último.
    reenviado = str(request.headers.get("x-forwarded-for", "") or "")
    partes = [p.strip() for p in reenviado.split(",") if p.strip()]
    if partes:
        return partes[-1]
    try:
        return str(request.client.host or "")
    except Exception:
        return ""


def ip_aproximada(request: Any) -> str:
    """Devuelve una IP ofuscada; nunca la IP completa del cliente."""
    crudo = _ip_cliente(request).strip().split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(crudo)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip.version == 4:
            a, b, _c, _d = str(ip).split(".")
            return f"{a}.{b}.x.x"
        partes = ip.exploded.split(":")
        return ":".join(partes[:3]) + "::/48"
    except Exception:
        return "desconocida"


def _validar(tabla: str, rol_app: str) -> None:
    if tabla not in TABLAS_PERMITIDAS:
        raise ValueError("Tabla de auditoría no permitida.")
    if rol_app not in ROLES_APP_PERMITIDOS:
        raise ValueError("Rol de aplicación no permitido.")


def _asegurar_tabla_intentos(conn, tabla: str, rol_app: str) -> None:
    _validar(tabla, rol_app)
    with conn.cursor() as cursor:
        cursor.execute(sql.SQL("""
            CREATE TABLE IF NOT EXISTS {} (
                id BIGSERIAL PRIMARY KEY,
                fecha TIMESTAMPTZ NOT NULL DEFAULT now(),
                usuario VARCHAR(255) NOT NULL,
                motivo VARCHAR(80) NOT NULL,
                ip_aproximada VARCHAR(80) NOT NULL DEFAULT 'desconocida',
                agente VARCHAR(300) NOT NULL DEFAULT ''
            )
        """).format(sql.Identifier(tabla)))
        cursor.execute(sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} (fecha DESC)").format(
            sql.Identifier(tabla + "_fecha_idx"), sql.Identifier(tabla)))
        cursor.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(
            sql.Identifier(tabla)))
    conn.commit()
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql.SQL(
                "REVOKE ALL ON TABLE {} FROM PUBLIC, anon, authenticated, {}"
            ).format(sql.Identifier(tabla), sql.Identifier(rol_app)))
        conn.commit()
    except Exception:
        # La tabla ya está creada y con RLS; si faltan los roles de Supabase
        # (por ejemplo en una base local), no se impide el inicio de sesión.
        try:
            conn.rollback()
        except Exception:
            pass


def registrar_intento_login(conn, tabla: str, rol_app: str, usuario: str,
                            motivo: str, request: Any) -> None:
    """Inserta un intento fallido y confirma. No recibe ni guarda la clave."""
    _asegurar_tabla_intentos(conn, tabla, rol_app)
    agente = str(request.headers.get("user-agent", "") or "")[:300]
    with conn.cursor() as cursor:
        cursor.execute(sql.SQL("""
            INSERT INTO {} (usuario, motivo, ip_aproximada, agente)
            VALUES (%s, %s, %s, %s)
        """).format(sql.Identifier(tabla)), (
            str(usuario or "")[:255],
            str(motivo or "desconocido")[:80],
            ip_aproximada(request)[:80],
            agente,
        ))
    conn.commit()
