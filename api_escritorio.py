# -*- coding: utf-8 -*-
"""Acceso seguro para ControlFlota de escritorio.

El instalador ya no lleva contraseñas. Después de validar el usuario y la
clave de Flota (bcrypt), este módulo crea un rol PostgreSQL temporal y expirable.
El escritorio lo usa solo en memoria.

También centraliza la validación de licencias y las llamadas a Gemini, para que
los secretos vivan únicamente en las variables de entorno de Render.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import bcrypt
import psycopg2
from fastapi import APIRouter, Header, HTTPException, Request
from psycopg2 import sql
from pydantic import BaseModel, Field

from auditoria_login import registrar_intento_login
from conexion import conectar_db, leer_credenciales, liberar_conexion

router = APIRouter(prefix="/escritorio", tags=["Escritorio"])

ROL_APP = os.environ.get("FLOTA_DB_APP_ROLE", "flota_app").strip() or "flota_app"
if not re.fullmatch(r"[a-z_][a-z0-9_]{0,55}", ROL_APP):
    ROL_APP = "flota_app"


def _entero_env(nombre: str, defecto: int, minimo: int, maximo: int) -> int:
    try:
        valor = int(os.environ.get(nombre, str(defecto)))
    except Exception:
        valor = defecto
    return max(minimo, min(maximo, valor))


SESION_HORAS = _entero_env("FLOTA_SESION_HORAS", 12, 1, 72)
MAX_INTENTOS = _entero_env("FLOTA_LOGIN_MAX_INTENTOS", 6, 1, 50)
VENTANA_INTENTOS_SEG = _entero_env("FLOTA_LOGIN_VENTANA_SEG", 600, 30, 86400)


class LoginEscritorioDatos(BaseModel):
    usuario: str = ""
    clave: str = ""


class LicenciaEscritorioDatos(BaseModel):
    hwid: str = ""
    software: str = "Control de Flota Automotriz"


class ContenidoIA(BaseModel):
    tipo: str = ""
    texto: Optional[str] = None
    mime_type: Optional[str] = None
    data_base64: Optional[str] = None


class IAEscritorioDatos(BaseModel):
    modelo: str = ""
    contenidos: list[ContenidoIA] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Límite de intentos del login de escritorio (en memoria por proceso)
# ---------------------------------------------------------------------------
_intentos: dict[str, list[float]] = {}
_intentos_lock = threading.Lock()


def _ip_cliente(request: Request) -> str:
    """IP del cliente según el último proxy confiable (no el primer XFF)."""
    reenviado = str(request.headers.get("x-forwarded-for", "") or "")
    partes = [p.strip() for p in reenviado.split(",") if p.strip()]
    if partes:
        return partes[-1]
    try:
        return str(request.client.host or "")
    except Exception:
        return ""


def _clave_intentos(request: Request, usuario: str) -> str:
    return "%s|%s" % (_ip_cliente(request), (usuario or "").strip().lower())


def _puede_intentar(clave: str) -> bool:
    ahora = time.monotonic()
    with _intentos_lock:
        vigentes = [t for t in _intentos.get(clave, []) if ahora - t < VENTANA_INTENTOS_SEG]
        if vigentes:
            _intentos[clave] = vigentes
        else:
            _intentos.pop(clave, None)
        return len(vigentes) < MAX_INTENTOS


def _registrar_intento_fallido(clave: str) -> None:
    with _intentos_lock:
        _intentos.setdefault(clave, []).append(time.monotonic())


def _limpiar_intentos(clave: str) -> None:
    with _intentos_lock:
        _intentos.pop(clave, None)


# ---------------------------------------------------------------------------
# Sesiones de escritorio
# ---------------------------------------------------------------------------
def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _asegurar_tabla_sesiones(cursor, conn) -> None:
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS flota_sesiones_escritorio (
            token_hash TEXT PRIMARY KEY,
            usuario VARCHAR(255) NOT NULL,
            rol_bd VARCHAR(80),
            creada_en TIMESTAMPTZ NOT NULL DEFAULT now(),
            expira_en TIMESTAMPTZ NOT NULL
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS flota_sesiones_escritorio_expira_idx
        ON flota_sesiones_escritorio (expira_en)
    """)
    cursor.execute("ALTER TABLE flota_sesiones_escritorio ENABLE ROW LEVEL SECURITY")
    try:
        cursor.execute("REVOKE ALL ON TABLE flota_sesiones_escritorio FROM anon, authenticated")
    except Exception:
        conn.rollback()
        # Si el proyecto no tiene esos roles (por ejemplo una base local de
        # pruebas), las instrucciones de seguridad anteriores ya se aplicaron.
        # Volver a crear la tabla no es necesario: solo se pierde este REVOKE.
        raise


def _validar_sesion_escritorio(conn, authorization: str) -> dict:
    token = (authorization or "").replace("Bearer ", "").replace("Token ", "").strip()
    if not token:
        raise HTTPException(status_code=401, detail="Sesion de escritorio no iniciada.")
    cursor = conn.cursor()
    cursor.execute("""
        SELECT s.usuario, s.expira_en, u.rol, u.permisos, u.activo
        FROM flota_sesiones_escritorio s
        LEFT JOIN usuarios u ON u.usuario = s.usuario
        WHERE s.token_hash = %s
    """, (_hash_token(token),))
    fila = cursor.fetchone()
    if not fila:
        raise HTTPException(status_code=401, detail="Sesion de escritorio no valida.")
    usuario, expira_en, rol, permisos, activo = fila
    if expira_en is None or expira_en <= datetime.now(timezone.utc):
        raise HTTPException(status_code=401, detail="La sesion de escritorio vencio. Inicia sesion otra vez.")
    if activo is not True:
        raise HTTPException(status_code=403, detail="El usuario esta desactivado.")
    return {
        "usuario": usuario,
        "rol": str(rol or ""),
        "permisos": permisos or "{}",
        "expira_en": expira_en.isoformat(),
    }


def _limpiar_sesiones_vencidas(conn) -> None:
    """Limpieza best-effort; nunca debe impedir un login valido."""
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM flota_sesiones_escritorio WHERE expira_en < now()")
        conn.commit()
        cursor.execute("""
            SELECT rolname FROM pg_roles
            WHERE rolname LIKE 'flota_ses_%'
              AND rolvaliduntil IS NOT NULL AND rolvaliduntil < now()
            ORDER BY rolvaliduntil LIMIT 15
        """)
        roles = [r[0] for r in cursor.fetchall()]
        conn.commit()
        for rol in roles:
            try:
                cursor.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(rol)))
                conn.commit()
            except Exception:
                conn.rollback()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def _crear_rol_temporal(conn) -> dict:
    """Crea un login PostgreSQL temporal, miembro del rol dueno flota_app."""
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ROL_APP,))
    if not cursor.fetchone():
        raise HTTPException(
            status_code=503,
            detail="La base aun no esta preparada para credenciales temporales (falta el rol de aplicacion).",
        )
    nombre_rol = "flota_ses_" + secrets.token_hex(10)
    clave_rol = secrets.token_urlsafe(36)
    expira = datetime.now(timezone.utc) + timedelta(hours=SESION_HORAS)
    try:
        cursor.execute(sql.SQL(
            "CREATE ROLE {} LOGIN PASSWORD {} VALID UNTIL {} IN ROLE {}"
        ).format(
            sql.Identifier(nombre_rol),
            sql.Literal(clave_rol),
            sql.Literal(expira.isoformat()),
            sql.Identifier(ROL_APP),
        ))
    except Exception:
        conn.rollback()
        raise HTTPException(status_code=500, detail="No se pudo emitir la credencial temporal.")
    return {"rol": nombre_rol, "clave": clave_rol, "expira": expira}


# ---------------------------------------------------------------------------
# Login de escritorio
# ---------------------------------------------------------------------------
@router.post("/login/")
def login_escritorio(datos: LoginEscritorioDatos, request: Request):
    """Valida un usuario de Flota y entrega credenciales temporales + token de API."""
    usuario = (datos.usuario or "").strip().lower()
    clave = datos.clave or ""
    if not usuario or not clave:
        raise HTTPException(status_code=400, detail="Faltan usuario y contrasena.")

    clave_limite = _clave_intentos(request, usuario)
    if not _puede_intentar(clave_limite):
        # Dejar evidencia también de los bloqueos por intentos, no solo de los
        # 401. Si falla el registro, se responde igual el 429.
        try:
            _conn_bloqueo = conectar_db()
            if _conn_bloqueo:
                try:
                    registrar_intento_login(
                        _conn_bloqueo, "flota_login_intentos", ROL_APP,
                        usuario, "bloqueado_por_intentos", request)
                finally:
                    liberar_conexion(_conn_bloqueo)
        except Exception as e:
            print("[escritorio/login] No se pudo registrar el bloqueo:",
                  type(e).__name__, str(e)[:200])
        raise HTTPException(status_code=429, detail="Demasiados intentos. Espera unos minutos.")

    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        cursor = conn.cursor()
        try:
            _asegurar_tabla_sesiones(cursor, conn)
            conn.commit()
        except Exception:
            # Puede faltar alguno de los roles de Supabase en una base de prueba.
            # La tabla de sesiones es igual de util sin ese REVOKE; si el error
            # fue de permisos sobre anon/authenticated, se intenta sin ellos.
            conn.rollback()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS flota_sesiones_escritorio (
                    token_hash TEXT PRIMARY KEY,
                    usuario VARCHAR(255) NOT NULL,
                    rol_bd VARCHAR(80),
                    creada_en TIMESTAMPTZ NOT NULL DEFAULT now(),
                    expira_en TIMESTAMPTZ NOT NULL
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS flota_sesiones_escritorio_expira_idx
                ON flota_sesiones_escritorio (expira_en)
            """)
            cursor.execute("ALTER TABLE flota_sesiones_escritorio ENABLE ROW LEVEL SECURITY")
            conn.commit()

        cursor.execute(
            "SELECT rol, permisos, clave_hash, activo FROM usuarios WHERE usuario = %s",
            (usuario,),
        )
        fila = cursor.fetchone()
        hash_valido = False
        if fila:
            try:
                hash_valido = bcrypt.checkpw(clave.encode("utf-8"), str(fila[2] or "").encode("utf-8"))
            except Exception:
                hash_valido = False
        if not fila or not hash_valido:
            _registrar_intento_fallido(clave_limite)
            motivo = "usuario_inexistente" if not fila else "contrasena_incorrecta"
            try:
                registrar_intento_login(
                    conn, "flota_login_intentos", ROL_APP, usuario, motivo, request
                )
            except Exception as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                print("[escritorio/login] No se pudo registrar el intento fallido:", type(e).__name__, str(e)[:200])
            raise HTTPException(status_code=401, detail="Usuario o contrasena incorrectos.")
        rol, permisos, _hash, activo = fila
        if activo is not True:
            try:
                registrar_intento_login(
                    conn, "flota_login_intentos", ROL_APP, usuario, "usuario_desactivado", request
                )
            except Exception as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                print("[escritorio/login] No se pudo registrar el intento desactivado:", type(e).__name__, str(e)[:200])
            raise HTTPException(status_code=403, detail="Este usuario esta desactivado.")

        _limpiar_sesiones_vencidas(conn)
        temporal = _crear_rol_temporal(conn)
        token = secrets.token_urlsafe(48)
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO flota_sesiones_escritorio (token_hash, usuario, rol_bd, expira_en)
            VALUES (%s, %s, %s, %s)
        """, (_hash_token(token), usuario, temporal["rol"], temporal["expira"]))
        conn.commit()
        _limpiar_intentos(clave_limite)

        cred = leer_credenciales()
        usuario_bd = temporal["rol"]
        if "." in str(cred.get("user", "")):
            usuario_bd += "." + str(cred["user"]).split(".", 1)[1]
        return {
            "token": token,
            "usuario": usuario,
            "rol": str(rol or "").strip(),
            "permisos": permisos or "{}",
            "expira_en": temporal["expira"].isoformat(),
            "db": {
                "host": str(cred.get("host", "")),
                "port": int(cred.get("port") or 0),
                "dbname": str(cred.get("dbname", "")),
                "user": usuario_bd,
                "password": temporal["clave"],
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        print("[escritorio/login] Error interno:", type(e).__name__, str(e)[:250])
        raise HTTPException(status_code=500, detail="No se pudo iniciar la sesion de escritorio.")
    finally:
        liberar_conexion(conn)


@router.get("/sesion/")
def estado_sesion_escritorio(authorization: str = Header(default="")):
    """Comprueba que el token de escritorio siga vigente."""
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        return _validar_sesion_escritorio(conn, authorization)
    finally:
        liberar_conexion(conn)


# ---------------------------------------------------------------------------
# Licencias (la clave de esa base vive solo en Render)
# ---------------------------------------------------------------------------
def _conectar_base_licencias():
    host = os.environ.get("SUPABASE_LIC_DB_HOST") or "aws-1-us-west-2.pooler.supabase.com"
    port = int(os.environ.get("SUPABASE_LIC_DB_PORT") or 6543)
    dbname = os.environ.get("SUPABASE_LIC_DB_NAME") or "postgres"
    user = os.environ.get("SUPABASE_LIC_DB_USER") or "postgres.nqjfptmupnrkmgvnbyly"
    password = os.environ.get("SUPABASE_LIC_DB_PASSWORD") or os.environ.get("LICENCIAS_DB_PASSWORD") or ""
    if not password:
        raise HTTPException(status_code=503, detail="El servicio de licencias no esta configurado en el servidor.")
    try:
        return psycopg2.connect(
            host=host, port=port, dbname=dbname, user=user, password=password,
            connect_timeout=8, sslmode="require",
        )
    except Exception as e:
        print("[escritorio/licencia] No se pudo conectar a licencias:", type(e).__name__, str(e)[:200])
        raise HTTPException(status_code=503, detail="No se pudo consultar la base de licencias.")


def _verificar_licencia_bd(hwid: str, software: str) -> tuple[bool, str]:
    conn = _conectar_base_licencias()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT e.estado, e.fecha_vencimiento, l.estado, l.fecha_vencimiento
            FROM lic_equipos e
            JOIN lic_asignaciones l ON e.licencia_id = l.id
            WHERE UPPER(TRIM(e.hwid)) = UPPER(TRIM(%s))
              AND UPPER(TRIM(l.software)) = UPPER(TRIM(%s))
        """, (hwid, software))
        resultados = cursor.fetchall()
    finally:
        conn.close()

    if not resultados:
        return False, (
            f"Este equipo no cuenta con una licencia para el software '{software}'.\n\n"
            f"HWID consultado: {hwid}\nSoftware: {software}"
        )

    hoy = datetime.now()
    fmt = "%d/%m/%Y"
    errores = []
    for estado_eq, venc_eq, estado_lic, venc_lic in resultados:
        valido = True
        if estado_eq != "Activa":
            errores.append(f"Acceso del equipo: {str(estado_eq).upper()}")
            valido = False
        if estado_lic != "Activa":
            errores.append(f"Licencia general: {str(estado_lic).upper()}")
            valido = False
        for etiqueta, fecha in (("Licencia de equipo vencida", venc_eq), ("Licencia general vencida", venc_lic)):
            try:
                if fecha and hoy > datetime.strptime(str(fecha), fmt):
                    errores.append(etiqueta)
                    valido = False
            except Exception:
                pass
        if valido:
            return True, "Licencia Válida"
    return False, "Acceso denegado. Razones:\n" + "\n".join(list(set(errores)))


@router.post("/licencia/verificar/")
def verificar_licencia_escritorio(
    datos: LicenciaEscritorioDatos,
    authorization: str = Header(default=""),
):
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        _validar_sesion_escritorio(conn, authorization)
    finally:
        liberar_conexion(conn)

    hwid = str(datos.hwid or "").strip().upper()
    software = str(datos.software or "").strip()
    if not hwid or not software:
        raise HTTPException(status_code=400, detail="Falta HWID o nombre del software.")
    valido, mensaje = _verificar_licencia_bd(hwid, software)
    return {"valido": valido, "mensaje": mensaje}


# ---------------------------------------------------------------------------
# Gemini: la clave de Google vive solo en Render
# ---------------------------------------------------------------------------
def _cliente_gemini():
    from google import genai
    from google.genai import types
    clave = os.environ.get("GEMINI_API_KEY", "").strip()
    if not clave:
        raise HTTPException(status_code=503, detail="El servicio de IA no esta configurado en el servidor.")
    return genai.Client(
        api_key=clave,
        http_options=types.HttpOptions(
            timeout=60000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


@router.post("/ia/generar/")
def generar_ia_escritorio(
    datos: IAEscritorioDatos,
    authorization: str = Header(default=""),
):
    """Proxy autenticado de Gemini para las funciones de IA de Flota."""
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        _validar_sesion_escritorio(conn, authorization)
    finally:
        liberar_conexion(conn)

    modelo = str(datos.modelo or "").strip()
    if not modelo or not re.fullmatch(r"[A-Za-z0-9._-]{3,100}", modelo):
        raise HTTPException(status_code=400, detail="Modelo de IA invalido.")
    if not datos.contenidos:
        raise HTTPException(status_code=400, detail="La solicitud de IA no contiene contenido.")
    try:
        from google.genai import types
        contenidos = []
        imagenes = 0
        for item in datos.contenidos:
            if item.tipo == "texto":
                contenidos.append(item.texto or "")
            elif item.tipo == "imagen":
                imagenes += 1
                if imagenes > 6:
                    raise HTTPException(status_code=413, detail="La solicitud contiene demasiadas imagenes.")
                if not item.data_base64 or not item.mime_type:
                    raise HTTPException(status_code=400, detail="Imagen de IA incompleta.")
                try:
                    crudo = base64.b64decode(item.data_base64, validate=True)
                except Exception:
                    raise HTTPException(status_code=400, detail="Imagen de IA invalida.")
                contenidos.append(types.Part.from_bytes(data=crudo, mime_type=item.mime_type))
            else:
                raise HTTPException(status_code=400, detail="Tipo de contenido de IA invalido.")
        opciones = dict(datos.config or {})
        # Limitar el maximo de salida evita que una sesion autenticada pida
        # respuestas enormes a costa de nuestra clave.
        try:
            if "max_output_tokens" in opciones:
                opciones["max_output_tokens"] = min(int(opciones["max_output_tokens"]), 2048)
        except Exception:
            opciones.pop("max_output_tokens", None)
        config = types.GenerateContentConfig(**opciones) if opciones else None
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail="Solicitud de IA invalida.") from e

    try:
        cliente = _cliente_gemini()
        argumentos = {"model": modelo, "contents": contenidos}
        if config is not None:
            argumentos["config"] = config
        respuesta = cliente.models.generate_content(**argumentos)
        return {"texto": getattr(respuesta, "text", "") or ""}
    except HTTPException:
        raise
    except Exception as e:
        detalle = str(e)[:500]
        print("[escritorio/ia] Error de Gemini:", detalle)
        raise HTTPException(status_code=502, detail="Gemini: " + detalle)
