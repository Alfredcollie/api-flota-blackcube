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
MAX_INTENTOS_IP = _entero_env("EVENTOS_LOGIN_MAX_INTENTOS_IP", 60, 5, 500)
VENTANA_INTENTOS_SEG = _entero_env("EVENTOS_LOGIN_VENTANA_SEG", 600, 30, 86400)
SOFTWARE_ASIGNADO = "Control de Eventos"
IA_MAX_IMAGENES = 6
IA_MAX_BYTES_IMAGEN = 8 * 1024 * 1024
IA_MAX_BYTES_TOTAL = 25 * 1024 * 1024
IA_MAX_TEXTO = 60000
IA_CONFIG_PERMITIDA = {"temperature", "max_output_tokens", "response_mime_type", "thinking_config"}
IA_MIME_PERMITIDOS = {"image/jpeg", "image/jpg", "image/png", "image/webp", "image/heic", "image/heif"}
IA_MODELOS_PERMITIDOS = {
    m.strip() for m in (os.environ.get("EVENTOS_IA_MODELOS")
                        or "gemini-3.5-flash-lite,gemini-3.6-flash,gemini-flash-latest").split(",")
    if m.strip()
}
MAX_NUBEFACT_BYTES = 2 * 1024 * 1024


class LoginEventosDatos(BaseModel):
    usuario: str = ""
    clave: str = ""


class NubefactDatos(BaseModel):
    payload: dict[str, Any] = Field(default_factory=dict)


_intentos: dict[str, list[float]] = {}
_intentos_lock = threading.Lock()


def _ip_cliente(request: Request) -> str:
    """IP del cliente vista por el último proxy confiable.

    El primer elemento de X-Forwarded-For lo puede escribir el cliente; el
    último es el que agregó el proxy (Render). Antes se usaba el primero y
    bastaba para saltarse el límite de intentos.
    """
    reenviado = str(request.headers.get("x-forwarded-for", "") or "")
    if reenviado:
        partes = [p.strip() for p in reenviado.split(",") if p.strip()]
        if partes:
            return partes[-1]
    try:
        return str(request.client.host or "")
    except Exception:
        return ""


def _clave_intentos(request: Request, usuario: str) -> str:
    return "eventos|%s|%s" % (_ip_cliente(request), (usuario or "").strip().lower())


def _clave_intentos_ip(request: Request) -> str:
    return "eventos|ip|%s" % _ip_cliente(request)


def _puede_intentar(clave: str, maximo: int = 0) -> bool:
    ahora = time.monotonic()
    with _intentos_lock:
        vigentes = [t for t in _intentos.get(clave, []) if ahora - t < VENTANA_INTENTOS_SEG]
        if vigentes:
            _intentos[clave] = vigentes
        else:
            _intentos.pop(clave, None)
        return len(vigentes) < int(maximo or MAX_INTENTOS)


def _registrar_intento_fallido(clave: str) -> None:
    with _intentos_lock:
        _intentos.setdefault(clave, []).append(time.monotonic())


def _limpiar_intentos(clave: str) -> None:
    with _intentos_lock:
        _intentos.pop(clave, None)


_DUMMY_HASH = None


def _dummy_hash() -> str:
    """Hash bcrypt de relleno: iguala el tiempo cuando el usuario no existe."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = bcrypt.hashpw(secrets.token_bytes(24), bcrypt.gensalt()).decode("ascii")
    return _DUMMY_HASH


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


def _tiene_permiso(sesion: dict, clave: str) -> bool:
    try:
        permisos = json.loads((sesion or {}).get("permisos") or "{}")
        return bool(permisos.get(clave))
    except Exception:
        return False


_CAMPOS_CONFIG_SENSIBLES = (
    "password", "passwd", "secret", "api_key", "apikey", "token",
    "clave", "credencial", "credential", "private_key", "contrasena",
)


def _limpiar_configuracion_nube(conn) -> int:
    """Quita credenciales guardadas en la configuración compartida de la nube.

    Devuelve cuántos campos eliminó. No imprime valores. Es idempotente.
    """
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT data FROM configuracion_sistema WHERE id = 1")
            fila = cur.fetchone()
        if not fila or fila[0] is None:
            return 0
        datos = fila[0]
        if isinstance(datos, str):
            try:
                datos = json.loads(datos)
            except Exception:
                return 0
        if not isinstance(datos, dict):
            return 0

        def _limpiar(obj):
            quitados = 0
            if isinstance(obj, dict):
                for k in list(obj.keys()):
                    if any(f in str(k).lower() for f in _CAMPOS_CONFIG_SENSIBLES):
                        obj.pop(k, None)
                        quitados += 1
                    else:
                        quitados += _limpiar(obj[k])
            elif isinstance(obj, list):
                for item in obj:
                    quitados += _limpiar(item)
            return quitados

        quitados = _limpiar(datos)
        if quitados:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE configuracion_sistema SET data = %s, "
                    "actualizado_el = CURRENT_TIMESTAMP WHERE id = 1",
                    (json.dumps(datos, ensure_ascii=False),),
                )
            conn.commit()
        return quitados
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        print("[eventos/login] limpieza de configuracion en la nube:",
              type(e).__name__, str(e)[:200])
        return 0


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
    if len(usuario) > 80 or len(clave) > 256:
        raise HTTPException(status_code=401, detail="Usuario o contrasena incorrectos.")
    clave_limite = _clave_intentos(request, usuario)
    clave_ip = _clave_intentos_ip(request)
    if not _puede_intentar(clave_limite) or not _puede_intentar(clave_ip, MAX_INTENTOS_IP):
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
        else:
            # Tiempo similar al de un usuario existente (evita enumeración por latencia).
            try:
                bcrypt.checkpw(clave.encode("utf-8"), _dummy_hash().encode("ascii"))
            except Exception:
                pass
        if not fila or not hash_valido:
            _registrar_intento_fallido(clave_limite)
            _registrar_intento_fallido(clave_ip)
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
            _registrar_intento_fallido(clave_limite)
            _registrar_intento_fallido(clave_ip)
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
        _limpiar_configuracion_nube(conn)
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
    if modelo not in IA_MODELOS_PERMITIDOS:
        raise HTTPException(status_code=400, detail="Modelo de IA no permitido.")
    if not datos.contenidos:
        raise HTTPException(status_code=400, detail="La solicitud de IA no contiene contenido.")
    try:
        from google.genai import types
        from api_escritorio import _cliente_gemini
        contenidos = []
        imagenes = 0
        total_bytes = 0
        for item in datos.contenidos:
            if item.tipo == "texto":
                texto = item.texto or ""
                if len(texto) > IA_MAX_TEXTO:
                    raise HTTPException(status_code=413, detail="El texto de la solicitud de IA es demasiado largo.")
                contenidos.append(texto)
            elif item.tipo == "imagen":
                imagenes += 1
                if imagenes > IA_MAX_IMAGENES:
                    raise HTTPException(status_code=413, detail="La solicitud contiene demasiadas imagenes.")
                if not item.data_base64 or not item.mime_type:
                    raise HTTPException(status_code=400, detail="Imagen de IA incompleta.")
                mime = str(item.mime_type).strip().lower()
                if mime not in IA_MIME_PERMITIDOS:
                    raise HTTPException(status_code=400, detail="Tipo de imagen de IA no permitido.")
                if len(item.data_base64) > (IA_MAX_BYTES_IMAGEN * 4 // 3) + 16:
                    raise HTTPException(status_code=413, detail="Imagen demasiado grande para IA.")
                try:
                    crudo = base64.b64decode(item.data_base64, validate=True)
                except Exception:
                    raise HTTPException(status_code=400, detail="Imagen de IA invalida.") from None
                if len(crudo) > IA_MAX_BYTES_IMAGEN or (total_bytes + len(crudo)) > IA_MAX_BYTES_TOTAL:
                    raise HTTPException(status_code=413, detail="Imagen demasiado grande para IA.")
                total_bytes += len(crudo)
                contenidos.append(types.Part.from_bytes(data=crudo, mime_type=mime))
            else:
                raise HTTPException(status_code=400, detail="Tipo de contenido de IA invalido.")
        opciones = {k: v for k, v in dict(datos.config or {}).items()
                    if k in IA_CONFIG_PERMITIDA}
        if "response_mime_type" in opciones and str(opciones["response_mime_type"]) not in (
                "application/json", "text/plain"):
            opciones.pop("response_mime_type", None)
        if "thinking_config" in opciones and not isinstance(opciones["thinking_config"], dict):
            opciones.pop("thinking_config", None)
        try:
            if "max_output_tokens" in opciones:
                opciones["max_output_tokens"] = min(max(1, int(opciones["max_output_tokens"])), 2048)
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
        raise HTTPException(
            status_code=502,
            detail="No se pudo procesar la solicitud de IA en este momento. Intente de nuevo.",
        )


@router.post("/nubefact/emitir/")
def emitir_nubefact_eventos(
    datos: NubefactDatos,
    authorization: str = Header(default=""),
):
    """Reenvía el comprobante a Nubefact con las credenciales del servidor."""
    conn = _conectar_eventos()
    try:
        sesion = _validar_sesion_eventos(conn, authorization)
    finally:
        conn.close()
    if not _tiene_permiso(sesion, "ventas"):
        raise HTTPException(status_code=403, detail="No tienes permiso de Ventas para emitir comprobantes.")
    url = os.environ.get("NUBEFACT_URL", "").strip()
    token = os.environ.get("NUBEFACT_TOKEN", "").strip()
    if not url or not token:
        raise HTTPException(status_code=503, detail="La facturacion electronica no esta configurada en el servidor.")
    if not isinstance(datos.payload, dict) or not datos.payload:
        raise HTTPException(status_code=400, detail="Falta el contenido del comprobante.")
    crudo = json.dumps(datos.payload, ensure_ascii=False).encode("utf-8")
    if len(crudo) > MAX_NUBEFACT_BYTES:
        raise HTTPException(status_code=413, detail="El comprobante es demasiado grande.")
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
