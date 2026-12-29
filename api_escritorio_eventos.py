# -*- coding: utf-8 -*-
"""Acceso seguro para Control de Eventos (escritorio).

Eventos sigue usando su propia base y su propio inicio de sesión, pero el
instalador ya no recibe contraseñas: la API valida el usuario, emite un rol
PostgreSQL temporal y actúa como intermediaria para licencias, Gemini y
la emisión electrónica de Nubefact.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt
import psycopg2
from fastapi import APIRouter, Header, HTTPException, Request
from psycopg2 import sql
from pydantic import BaseModel, Field

from api_escritorio import IAEscritorioDatos, LicenciaEscritorioDatos, _verificar_licencia_bd
from auditoria_login import registrar_intento_login

router = APIRouter(prefix="/eventos/escritorio", tags=["Escritorio Eventos"])

ROL_APP = "app_control_eventos"
ROL_APP_SEGURO = ROL_APP if re.fullmatch(r"[a-z_][a-z0-9_]{0,55}", ROL_APP) else "app_control_eventos"


def _entero_env(nombre: str, defecto: int, minimo: int, maximo: int) -> int:
    try:
        valor = int(os.environ.get(nombre, str(defecto)))
    except Exception:
        valor = defecto
    return max(minimo, min(maximo, valor))


SESION_HORAS = _entero_env("EVENTOS_SESION_HORAS", 12, 1, 72)
MAX_INTENTOS = _entero_env("EVENTOS_LOGIN_MAX_INTENTOS", 6, 1, 50)
VENTANA_INTENTOS_SEG = _entero_env("EVENTOS_LOGIN_VENTANA_SEG", 600, 30, 86400)
SOFTWARE_ASIGNADO = "Control de Eventos"


class LoginEventosDatos(BaseModel):
    usuario: str = ""
    clave: str = ""


class NubefactDatos(BaseModel):
    payload: dict[str, Any] = Field(default_factory=dict)


_intentos: dict[str, list[float]] = {}
_intentos_lock = threading.Lock()


def _clave_intentos(request: Request, usuario: str) -> str:
    reenviado = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    ip = reenviado or (request.client.host if request.client else "")
    return "eventos|%s|%s" % (ip, (usuario or "").strip().lower())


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


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _conectar_eventos():
    host = os.environ.get("EVENTOS_DB_HOST") or "aws-1-us-west-2.pooler.supabase.com"
    port = int(os.environ.get("EVENTOS_DB_PORT") or 6543)
    dbname = os.environ.get("EVENTOS_DB_NAME") or "postgres"
    user = os.environ.get("EVENTOS_DB_USER") or "postgres.xqhlkmqiwkeldpcxomhb"
    password = os.environ.get("EVENTOS_DB_PASSWORD") or ""
    if not password:
        raise HTTPException(status_code=503, detail="El servicio de Eventos no esta configurado en el servidor.")
    try:
        return psycopg2.connect(
            host=host, port=port, dbname=dbname, user=user, password=password,
            connect_timeout=10, sslmode="require",
        )
    except Exception as e:
        print("[eventos] No se pudo conectar a la base:", type(e).__name__, str(e)[:200])
        raise HTTPException(status_code=503, detail="No se pudo consultar la base de Eventos.")


def _asegurar_tabla_sesiones(cursor, conn) -> None:
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS eventos_sesiones_escritorio (
            token_hash TEXT PRIMARY KEY,
            usuario VARCHAR(255) NOT NULL,
            rol_bd VARCHAR(80),
            creada_en TIMESTAMPTZ NOT NULL DEFAULT now(),
            expira_en TIMESTAMPTZ NOT NULL
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS eventos_sesiones_escritorio_expira_idx
        ON eventos_sesiones_escritorio (expira_en)
    """)
    cursor.execute("ALTER TABLE eventos_sesiones_escritorio ENABLE ROW LEVEL SECURITY")
    try:
        cursor.execute(
            "REVOKE ALL ON TABLE eventos_sesiones_escritorio FROM PUBLIC, anon, authenticated, app_control_eventos"
        )
        conn.commit()
    except Exception:
        conn.rollback()


def _validar_sesion_eventos(conn, authorization: str) -> dict:
    token = (authorization or "").replace("Bearer ", "").replace("Token ", "").strip()
    if not token:
        raise HTTPException(status_code=401, detail="Sesion de Eventos no iniciada.")
    cursor = conn.cursor()
    cursor.execute("""
        SELECT s.usuario, s.expira_en, u.rol, u.permisos, u.activo
        FROM eventos_sesiones_escritorio s
        LEFT JOIN usuarios u ON u.usuario = s.usuario
        WHERE s.token_hash = %s
    """, (_hash_token(token),))
    fila = cursor.fetchone()
    if not fila:
        raise HTTPException(status_code=401, detail="Sesion de Eventos no valida.")
    usuario, expira_en, rol, permisos, activo = fila
    if expira_en is None or expira_en <= datetime.now(timezone.utc):
        raise HTTPException(status_code=401, detail="La sesion de Eventos vencio. Inicia sesion otra vez.")
    if activo is not True:
        raise HTTPException(status_code=403, detail="El usuario esta desactivado.")
    return {
        "usuario": usuario,
        "rol": str(rol or ""),
        "permisos": permisos or "{}",
        "expira_en": expira_en.isoformat(),
    }


def _limpiar_sesiones_vencidas(conn) -> None:
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM eventos_sesiones_escritorio WHERE expira_en < now()")
        conn.commit()
        cursor.execute("""
            SELECT rolname FROM pg_roles
            WHERE rolname LIKE 'eventos_ses_%'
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
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ROL_APP_SEGURO,))
    if not cursor.fetchone():
        raise HTTPException(status_code=503, detail="La base de Eventos aun no esta preparada para credenciales temporales.")
    nombre_rol = "eventos_ses_" + secrets.token_hex(10)
    clave_rol = secrets.token_urlsafe(36)
    expira = datetime.now(timezone.utc) + timedelta(hours=SESION_HORAS)
    try:
        cursor.execute(sql.SQL(
            "CREATE ROLE {} LOGIN PASSWORD {} VALID UNTIL {} IN ROLE {}"
        ).format(
            sql.Identifier(nombre_rol), sql.Literal(clave_rol),
            sql.Literal(expira.isoformat()), sql.Identifier(ROL_APP_SEGURO),
        ))
    except Exception:
        conn.rollback()
        raise HTTPException(status_code=500, detail="No se pudo emitir la credencial temporal de Eventos.")
    return {"rol": nombre_rol, "clave": clave_rol, "expira": expira}


@router.post("/login/")
def login_eventos(datos: LoginEventosDatos, request: Request):
    usuario = (datos.usuario or "").strip().lower()
    clave = datos.clave or ""
    if not usuario or not clave:
        raise HTTPException(status_code=400, detail="Faltan usuario y contrasena.")
    clave_limite = _clave_intentos(request, usuario)
    if not _puede_intentar(clave_limite):
        # Dejar evidencia también de los bloqueos por intentos, no solo de los
        # 401. Si falla el registro, se responde igual el 429.
        try:
            _conn_bloqueo = _conectar_eventos()
        except Exception:
            _conn_bloqueo = None
        if _conn_bloqueo:
            try:
                registrar_intento_login(
                    _conn_bloqueo, "eventos_login_intentos", ROL_APP_SEGURO,
                    usuario, "bloqueado_por_intentos", request)
            except Exception as e:
                print("[eventos/login] No se pudo registrar el bloqueo:",
                      type(e).__name__, str(e)[:200])
            finally:
                try:
                    _conn_bloqueo.close()
                except Exception:
                    pass
        raise HTTPException(status_code=429, detail="Demasiados intentos. Espera unos minutos.")
    conn = _conectar_eventos()
    try:
        cursor = conn.cursor()
        _asegurar_tabla_sesiones(cursor, conn)
        conn.commit()
        cursor.execute("SELECT rol, permisos, clave_hash, activo FROM usuarios WHERE usuario = %s", (usuario,))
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
                    conn, "eventos_login_intentos", ROL_APP_SEGURO, usuario, motivo, request
                )
            except Exception as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                print("[eventos/login] No se pudo registrar el intento fallido:", type(e).__name__, str(e)[:200])
            raise HTTPException(status_code=401, detail="Usuario o contrasena incorrectos.")
        rol, permisos, _hash, activo = fila
        if activo is not True:
            try:
                registrar_intento_login(
                    conn, "eventos_login_intentos", ROL_APP_SEGURO, usuario,
                    "usuario_desactivado", request
                )
            except Exception as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                print("[eventos/login] No se pudo registrar el intento desactivado:", type(e).__name__, str(e)[:200])
            raise HTTPException(status_code=403, detail="Este usuario esta desactivado.")
        _limpiar_sesiones_vencidas(conn)
        temporal = _crear_rol_temporal(conn)
        token = secrets.token_urlsafe(48)
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO eventos_sesiones_escritorio (token_hash, usuario, rol_bd, expira_en)
            VALUES (%s, %s, %s, %s)
        """, (_hash_token(token), usuario, temporal["rol"], temporal["expira"]))
        conn.commit()
        _limpiar_intentos(clave_limite)
        usuario_bd = temporal["rol"]
        usuario_api = os.environ.get("EVENTOS_DB_USER") or "postgres.xqhlkmqiwkeldpcxomhb"
        if "." in usuario_api:
            usuario_bd += "." + usuario_api.split(".", 1)[1]
        return {
            "token": token,
            "usuario": usuario,
            "rol": str(rol or "").strip(),
            "permisos": permisos or "{}",
            "expira_en": temporal["expira"].isoformat(),
            "db": {
                "host": os.environ.get("EVENTOS_DB_HOST") or "aws-1-us-west-2.pooler.supabase.com",
                "port": int(os.environ.get("EVENTOS_DB_PORT") or 6543),
                "dbname": os.environ.get("EVENTOS_DB_NAME") or "postgres",
                "user": usuario_bd,
                "password": temporal["clave"],
                "role": ROL_APP_SEGURO,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        print("[eventos/login] Error interno:", type(e).__name__, str(e)[:250])
        raise HTTPException(status_code=500, detail="No se pudo iniciar la sesion de Eventos.")
    finally:
        try:
            conn.close()
        except Exception:
            pass


@router.get("/sesion/")
def estado_sesion_eventos(authorization: str = Header(default="")):
    conn = _conectar_eventos()
    try:
        return _validar_sesion_eventos(conn, authorization)
    finally:
        conn.close()


@router.post("/licencia/verificar/")
def verificar_licencia_eventos(
    datos: LicenciaEscritorioDatos,
    authorization: str = Header(default=""),
):
    conn = _conectar_eventos()
    try:
        _validar_sesion_eventos(conn, authorization)
    finally:
        conn.close()
    hwid = str(datos.hwid or "").strip().upper()
    if not hwid:
        raise HTTPException(status_code=400, detail="Falta HWID.")
    valido, mensaje = _verificar_licencia_bd(hwid, SOFTWARE_ASIGNADO)
    return {"valido": valido, "mensaje": mensaje}


@router.post("/ia/generar/")
def generar_ia_eventos(
    datos: IAEscritorioDatos,
    authorization: str = Header(default=""),
):
    conn = _conectar_eventos()
    try:
        _validar_sesion_eventos(conn, authorization)
    finally:
        conn.close()
    modelo = str(datos.modelo or "").strip()
    if not modelo or not re.fullmatch(r"[A-Za-z0-9._-]{3,100}", modelo):
        raise HTTPException(status_code=400, detail="Modelo de IA invalido.")
    if not datos.contenidos:
        raise HTTPException(status_code=400, detail="La solicitud de IA no contiene contenido.")
    try:
        from google.genai import types
        from api_escritorio import _cliente_gemini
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
                crudo = base64.b64decode(item.data_base64, validate=True)
                contenidos.append(types.Part.from_bytes(data=crudo, mime_type=item.mime_type))
            else:
                raise HTTPException(status_code=400, detail="Tipo de contenido de IA invalido.")
        opciones = dict(datos.config or {})
        try:
            if "max_output_tokens" in opciones:
                opciones["max_output_tokens"] = min(int(opciones["max_output_tokens"]), 2048)
        except Exception:
            opciones.pop("max_output_tokens", None)
        config = types.GenerateContentConfig(**opciones) if opciones else None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Solicitud de IA invalida.")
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
        print("[eventos/ia] Error de Gemini:", detalle)
        raise HTTPException(status_code=502, detail="Gemini: " + detalle)


@router.post("/nubefact/emitir/")
def emitir_nubefact_eventos(
    datos: NubefactDatos,
    authorization: str = Header(default=""),
):
    """Reenvía el comprobante a Nubefact con las credenciales del servidor."""
    conn = _conectar_eventos()
    try:
        _validar_sesion_eventos(conn, authorization)
    finally:
        conn.close()
    url = os.environ.get("NUBEFACT_URL", "").strip()
    token = os.environ.get("NUBEFACT_TOKEN", "").strip()
    if not url or not token:
        raise HTTPException(status_code=503, detail="La facturacion electronica no esta configurada en el servidor.")
    if not isinstance(datos.payload, dict) or not datos.payload:
        raise HTTPException(status_code=400, detail="Falta el contenido del comprobante.")
    crudo = json.dumps(datos.payload, ensure_ascii=False).encode("utf-8")
    peticion = urllib.request.Request(url, data=crudo, method="POST")
    peticion.add_header("Content-Type", "application/json")
    peticion.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(peticion, timeout=20) as respuesta:
            cuerpo = respuesta.read().decode("utf-8", "replace")
            try:
                return {"ok": True, "status": respuesta.status, "data": json.loads(cuerpo)}
            except Exception:
                return {"ok": True, "status": respuesta.status, "data": {"raw": cuerpo[:5000]}}
    except urllib.error.HTTPError as e:
        cuerpo = ""
        try:
            cuerpo = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        return {"ok": False, "status": e.code, "error": cuerpo[:5000] or str(e.reason)}
    except Exception as e:
        return {"ok": False, "status": 0, "error": "No se pudo conectar con Nubefact: " + str(e)[:300]}
