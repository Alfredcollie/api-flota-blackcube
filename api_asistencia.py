# -*- coding: utf-8 -*-
"""Asistencia GPS con reconocimiento facial para los choferes de Flota.

La app Android (Flutter) usa estos endpoints para:
  * listar los choferes activos y las ubicaciones permitidas,
  * obtener la Foto Carnet de referencia (se compara EN EL TELÉFONO),
  * registrar una marca con fecha/hora del servidor, coordenadas GPS y selfie.

Reglas de negocio acordadas:
  * Solo se puede marcar dentro del radio de una ubicación activa configurada
    en Configuración General del programa de Flota (tabla configuracion_geocerca).
  * La primera marca del día (hora de Perú) es la LLEGADA y la última es la
    SALIDA. Si solo hay una marca, queda como llegada y no hay salida.
  * Cada marca exige selfie y verificación facial contra la Foto Carnet del
    chofer. La comparación se hace en el celular; aquí se guarda la evidencia y
    se exige que el resultado supere el umbral configurado.
"""
from __future__ import annotations

import base64
import io
import math
import os
import re
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from conexion import conectar_db, liberar_conexion

router = APIRouter(prefix="/asistencia", tags=["Asistencia GPS"])

# Perú no tiene horario de verano: UTC-5 todo el año.
TZ_LIMA = timezone(timedelta(hours=-5), "America/Lima")

# Umbral de similitud coseno que debe alcanzar la comparación facial en el
# celular. Se puede ajustar en Render con la variable ASISTENCIA_UMBRAL_FACIAL.
try:
    UMBRAL_FACIAL = float(os.environ.get("ASISTENCIA_UMBRAL_FACIAL", "0.42"))
except Exception:
    UMBRAL_FACIAL = 0.42
UMBRAL_FACIAL = max(0.0, min(1.0, UMBRAL_FACIAL))

RADIO_DEFECTO_M = 30.0
RADIO_MAXIMO_M = 500.0
RADIO_TIERRA_M = 6371000.0
MAX_SELFIE_BYTES = 4 * 1024 * 1024
MAX_TABLERO_BYTES = 8 * 1024 * 1024

_schema_listo = False


def _asegurar_esquema(cursor, conn):
    """Crea las tablas/columnas de asistencia una sola vez por proceso."""
    global _schema_listo
    if _schema_listo:
        return
    sentencias = [
        "CREATE TABLE IF NOT EXISTS configuracion_geocerca ("
        " id SERIAL PRIMARY KEY,"
        " latitud NUMERIC,"
        " longitud NUMERIC,"
        " radio NUMERIC,"
        " estado VARCHAR(20) DEFAULT 'Activo')",
        "ALTER TABLE configuracion_geocerca ADD COLUMN IF NOT EXISTS nombre VARCHAR(150) DEFAULT ''",
        "ALTER TABLE configuracion_geocerca ADD COLUMN IF NOT EXISTS actualizado_en TIMESTAMPTZ DEFAULT now()",
        "CREATE TABLE IF NOT EXISTS asistencia_biometria ("
        " dni VARCHAR(30) PRIMARY KEY,"
        " foto_base64 TEXT NOT NULL,"
        " foto_mime VARCHAR(60) DEFAULT 'image/jpeg',"
        " foto_sha256 VARCHAR(64) DEFAULT '',"
        " actualizado_en TIMESTAMPTZ DEFAULT now())",
        "CREATE TABLE IF NOT EXISTS asistencia_marcaciones ("
        " id BIGSERIAL PRIMARY KEY,"
        " dni VARCHAR(30) NOT NULL,"
        " chofer_nombre VARCHAR(255) NOT NULL DEFAULT '',"
        " fecha_hora TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " fecha_hora_cliente TIMESTAMPTZ,"
        " latitud NUMERIC(12,8),"
        " longitud NUMERIC(12,8),"
        " precision_gps NUMERIC(10,2),"
        " ubicacion_id INTEGER,"
        " ubicacion_nombre VARCHAR(150) DEFAULT '',"
        " distancia_metros NUMERIC(10,2),"
        " radio_metros NUMERIC(10,2),"
        " selfie_base64 TEXT,"
        " selfie_mime VARCHAR(60) DEFAULT 'image/jpeg',"
        " similitud_facial NUMERIC(8,5),"
        " verificado_facial BOOLEAN NOT NULL DEFAULT FALSE,"
        " clave_cliente VARCHAR(100),"
        " placa VARCHAR(30),"
        " actividad VARCHAR(30),"
        " foto_tablero_base64 TEXT,"
        " foto_tablero_en TIMESTAMPTZ,"
        " tablero_obligatorio BOOLEAN NOT NULL DEFAULT TRUE,"
        " creado_en TIMESTAMPTZ NOT NULL DEFAULT now())",
        "ALTER TABLE asistencia_marcaciones ADD COLUMN IF NOT EXISTS placa VARCHAR(30)",
        "ALTER TABLE asistencia_marcaciones ADD COLUMN IF NOT EXISTS actividad VARCHAR(30)",
        "ALTER TABLE asistencia_marcaciones ADD COLUMN IF NOT EXISTS foto_tablero_base64 TEXT",
        "ALTER TABLE asistencia_marcaciones ADD COLUMN IF NOT EXISTS foto_tablero_en TIMESTAMPTZ",
        "ALTER TABLE asistencia_marcaciones ADD COLUMN IF NOT EXISTS tablero_obligatorio BOOLEAN NOT NULL DEFAULT TRUE",
        "ALTER TABLE asistencia_marcaciones ALTER COLUMN latitud DROP NOT NULL",
        "ALTER TABLE asistencia_marcaciones ALTER COLUMN longitud DROP NOT NULL",
        "ALTER TABLE choferes ADD COLUMN IF NOT EXISTS es_descansero BOOLEAN NOT NULL DEFAULT FALSE",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_asistencia_marcaciones_clave "
        " ON asistencia_marcaciones (clave_cliente) WHERE clave_cliente IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_asistencia_marcaciones_dni_fecha "
        " ON asistencia_marcaciones (dni, fecha_hora DESC)",
        "CREATE INDEX IF NOT EXISTS idx_asistencia_marcaciones_fecha "
        " ON asistencia_marcaciones (fecha_hora DESC)",
    ]
    fallos = []
    for sql in sentencias:
        try:
            cursor.execute(sql)
        except Exception as e:
            fallos.append(f"{sql[:48]} -> {e}")
            try:
                conn.rollback()
            except Exception:
                pass
    try:
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    if fallos:
        print("[AVISO asistencia] no se pudieron aplicar todas las sentencias: " + " | ".join(fallos)[:500])
    else:
        _schema_listo = True
        print("[OK] Esquema de Asistencia GPS verificado.")


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def _limpiar_dni(valor: Any) -> str:
    return re.sub(r"\s+", "", str(valor or ""))


def _a_float(valor: Any, defecto: Optional[float] = None) -> Optional[float]:
    try:
        if valor is None or str(valor).strip() == "":
            return defecto
        return float(str(valor).replace(",", "."))
    except Exception:
        return defecto


def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distancia en metros entre dos coordenadas (fórmula del haversine)."""
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    a = max(0.0, min(1.0, a))
    return 2.0 * RADIO_TIERRA_M * math.asin(math.sqrt(a))


def _ahora_lima() -> datetime:
    return datetime.now(TZ_LIMA)


def _iso(valor: Any) -> Optional[str]:
    if isinstance(valor, datetime):
        if valor.tzinfo is None:
            valor = valor.replace(tzinfo=timezone.utc)
        return valor.astimezone(timezone.utc).isoformat()
    return None


def _hora_texto(valor: Any) -> Optional[str]:
    if not isinstance(valor, datetime):
        return None
    if valor.tzinfo is None:
        valor = valor.replace(tzinfo=timezone.utc)
    return valor.astimezone(TZ_LIMA).strftime("%H:%M:%S")


def _fecha_lima(valor: datetime) -> date:
    if valor.tzinfo is None:
        valor = valor.replace(tzinfo=timezone.utc)
    return valor.astimezone(TZ_LIMA).date()


def _fecha_texto(dia: date) -> str:
    return dia.strftime("%d/%m/%Y")


def _duracion_texto(minutos: Optional[int]) -> Optional[str]:
    if minutos is None:
        return None
    horas, mins = divmod(int(minutos), 60)
    return f"{horas} h {mins:02d} min"


# ---------------------------------------------------------------------------
# Modelos de entrada
# ---------------------------------------------------------------------------
class MarcaDatos(BaseModel):
    dni: str = ""
    latitud: float
    longitud: float
    precision_gps: Optional[float] = None
    selfie_base64: str = ""
    selfie_mime: Optional[str] = "image/jpeg"
    similitud_facial: Optional[float] = None
    verificado_facial: bool = False
    clave_cliente: Optional[str] = None
    fecha_hora_cliente: Optional[str] = None
    placa: Optional[str] = None
    actividad: Optional[str] = None


class PlacaDatos(BaseModel):
    dni: str = ""
    placa: str = ""
    # Fecha de la jornada en hora de Perú (YYYY-MM-DD). Si falta, se usa hoy.
    fecha: Optional[str] = None


class ActividadDatos(BaseModel):
    dni: str = ""
    actividad: str = ""
    # Fecha de la jornada en hora de Perú (YYYY-MM-DD). Si falta, se usa hoy.
    fecha: Optional[str] = None


class TableroDatos(BaseModel):
    id: int = 0
    dni: str = ""
    foto_base64: str = ""


class DispositivoDatos(BaseModel):
    dni: str = ""
    device_id: str = ""


# ---------------------------------------------------------------------------
# Consultas de apoyo
# ---------------------------------------------------------------------------
def _geocercas(cursor, solo_activas: bool = True) -> list[dict[str, Any]]:
    cursor.execute(
        "SELECT id, COALESCE(nombre, ''), latitud, longitud, COALESCE(radio, %s), "
        "       COALESCE(estado, 'Activo') "
        "FROM configuracion_geocerca ORDER BY id",
        (RADIO_DEFECTO_M,),
    )
    resultado = []
    for r in cursor.fetchall():
        lat = _a_float(r[2])
        lon = _a_float(r[3])
        radio = _a_float(r[4], RADIO_DEFECTO_M) or RADIO_DEFECTO_M
        estado = str(r[5] or "Activo").strip().lower()
        activa = estado not in ("inactivo", "inactiva", "false", "0", "no")
        if solo_activas and not activa:
            continue
        if lat is None or lon is None:
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        if radio <= 0:
            radio = RADIO_DEFECTO_M
        resultado.append({
            "id": int(r[0]),
            "nombre": str(r[1] or "").strip() or f"Ubicación {r[0]}",
            "latitud": lat,
            "longitud": lon,
            "radio_metros": round(radio, 2),
            "activa": activa,
        })
    return resultado


def _chofer_activo(cursor, dni: str) -> Optional[dict[str, Any]]:
    cursor.execute(
        "SELECT BTRIM(dni), nombres, COALESCE(movil_asignado, ''), "
        "       COALESCE(es_descansero, FALSE) "
        "FROM choferes "
        "WHERE BTRIM(dni) = %s AND LOWER(BTRIM(COALESCE(estado, ''))) = 'activo' LIMIT 1",
        (dni,),
    )
    r = cursor.fetchone()
    if not r:
        return None
    return {"dni": str(r[0]).strip(), "nombre": str(r[1] or "").strip(),
            "movil": str(r[2] or "").strip(), "descansero": bool(r[3])}


def _normalizar_placa(valor: Any) -> str:
    """Compara placas ignorando guiones, espacios y mayúsculas/minúsculas."""
    return re.sub(r"[^A-Z0-9]", "", str(valor or "").upper())


def _vehiculos_operativos(cursor) -> list[dict[str, Any]]:
    """Unidades que el chofer puede seleccionar (estado Operativo de Flota)."""
    cursor.execute(
        "SELECT BTRIM(COALESCE(placa, '')), COALESCE(marca, ''), COALESCE(modelo, ''), "
        "       COALESCE(categoria, '') "
        "FROM flota_vehiculos "
        "WHERE LOWER(BTRIM(COALESCE(estado, ''))) = 'operativo' "
        "  AND BTRIM(COALESCE(placa, '')) <> '' "
        "ORDER BY BTRIM(placa)"
    )
    vehiculos = []
    for r in cursor.fetchall():
        marca = str(r[1] or "").strip()
        modelo = str(r[2] or "").strip()
        vehiculos.append({
            "placa": str(r[0] or "").strip(),
            "marca": marca,
            "modelo": modelo,
            "categoria": str(r[3] or "").strip(),
            "descripcion": ("%s %s" % (marca, modelo)).strip(),
        })
    return vehiculos


def _placa_operativa(cursor, valor: Any) -> Optional[str]:
    """Devuelve la placa canónica de Flota si está Operativa; si no, None."""
    buscada = _normalizar_placa(valor)
    if not buscada:
        return None
    for v in _vehiculos_operativos(cursor):
        if _normalizar_placa(v["placa"]) == buscada:
            return v["placa"]
    return None


def _unidades_tomadas(cursor, dia: date) -> dict[str, list[dict[str, str]]]:
    """Unidades ya tomadas en la jornada del día (hora Perú).

    Una unidad cuenta como tomada si hay cualquier marca de ese día con su
    placa, aunque su chofer ya haya registrado la salida: no se libera durante
    el mismo día. Devuelve {placa_normalizada: [choferes que la usaron]}.
    """
    inicio = datetime.combine(dia, time.min, tzinfo=TZ_LIMA).astimezone(timezone.utc)
    fin = inicio + timedelta(days=1)
    cursor.execute(
        "SELECT COALESCE(BTRIM(m.placa), ''), BTRIM(m.dni), "
        "       COALESCE(NULLIF(BTRIM(m.chofer_nombre), ''), c.nombres, '') "
        "FROM asistencia_marcaciones m "
        "LEFT JOIN choferes c ON BTRIM(c.dni) = BTRIM(m.dni) "
        "WHERE m.fecha_hora >= %s AND m.fecha_hora < %s "
        "  AND COALESCE(BTRIM(m.placa), '') <> '' "
        "ORDER BY m.fecha_hora ASC, m.id ASC",
        (inicio, fin),
    )
    tomadas: dict[str, list[dict[str, str]]] = {}
    vistos: set[tuple[str, str]] = set()
    for placa, dni, nombre in cursor.fetchall():
        norm = _normalizar_placa(placa)
        if not norm:
            continue
        dni_txt = str(dni or "").strip()
        clave = (norm, dni_txt)
        if clave in vistos:
            continue
        vistos.add(clave)
        tomadas.setdefault(norm, []).append({
            "placa": str(placa or "").strip(),
            "dni": dni_txt,
            "nombre": str(nombre or "").strip() or dni_txt,
        })
    return tomadas


def _unidad_tomada_por_otro(tomadas: dict[str, list[dict[str, str]]],
                            placa: Any, dni_actual: str) -> Optional[dict[str, str]]:
    """Devuelve el otro chofer que ya usó esa placa en el día, si existe."""
    dni_actual = str(dni_actual or "").strip()
    for dueno in tomadas.get(_normalizar_placa(placa), []):
        if dueno.get("dni") != dni_actual:
            return dueno
    return None


def _actividad_canonica(valor: Any) -> Optional[str]:
    """Devuelve «Despacho» o «Producción» (sin importar tildes/minúsculas)."""
    texto = str(valor or "").strip().lower()
    texto = "".join(
        c for c in unicodedata.normalize("NFKD", texto)
        if not unicodedata.combining(c)
    )
    if texto == "despacho":
        return "Despacho"
    if texto == "produccion":
        return "Producción"
    return None


def _procesar_selfie(texto: str) -> tuple[str, str]:
    """Valida la selfie, la reencuadra a un tamaño razonable y devuelve
    (base64, mime). Lanza HTTPException(400) si no es una imagen válida."""
    crudo = str(texto or "").strip()
    if crudo.startswith("data:"):
        if "," not in crudo:
            raise HTTPException(status_code=400, detail="La selfie no es válida.")
        crudo = crudo.split(",", 1)[1]
    if not crudo:
        raise HTTPException(status_code=400, detail="Falta la selfie de la marcación.")
    try:
        datos = base64.b64decode(crudo, validate=True)
    except Exception:
        try:
            datos = base64.b64decode(crudo + "=" * (-len(crudo) % 4))
        except Exception:
            raise HTTPException(status_code=400, detail="La selfie no está en base64 válido.")
    if not datos or len(datos) < 800:
        raise HTTPException(status_code=400, detail="La selfie está vacía o es demasiado pequeña.")
    if len(datos) > MAX_SELFIE_BYTES:
        raise HTTPException(status_code=400, detail="La selfie supera el tamaño permitido.")
    try:
        from PIL import Image, ImageOps
        imagen = Image.open(io.BytesIO(datos))
        imagen.verify()
        imagen = Image.open(io.BytesIO(datos))
        imagen = ImageOps.exif_transpose(imagen).convert("RGB")
        imagen.thumbnail((480, 480))
        salida = io.BytesIO()
        imagen.save(salida, format="JPEG", quality=82, optimize=True)
        datos = salida.getvalue()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="La selfie no es una imagen válida.")
    return base64.b64encode(datos).decode("ascii"), "image/jpeg"


def _procesar_foto_tablero(texto: str) -> str:
    """Valida y comprime la foto del tablero (evidencia de kilometraje)."""
    crudo = str(texto or "").strip()
    if crudo.startswith("data:"):
        if "," not in crudo:
            raise HTTPException(status_code=400, detail="La foto del tablero no es válida.")
        crudo = crudo.split(",", 1)[1]
    if not crudo:
        raise HTTPException(status_code=400, detail="Falta la foto del tablero.")
    try:
        datos = base64.b64decode(crudo, validate=True)
    except Exception:
        try:
            datos = base64.b64decode(crudo + "=" * (-len(crudo) % 4))
        except Exception:
            raise HTTPException(
                status_code=400, detail="La foto del tablero no está en base64 válido.")
    if not datos or len(datos) < 800:
        raise HTTPException(
            status_code=400, detail="La foto del tablero está vacía o es demasiado pequeña.")
    if len(datos) > MAX_TABLERO_BYTES:
        raise HTTPException(
            status_code=400, detail="La foto del tablero supera el tamaño permitido.")
    try:
        from PIL import Image, ImageOps
        imagen = Image.open(io.BytesIO(datos))
        imagen.verify()
        imagen = Image.open(io.BytesIO(datos))
        imagen = ImageOps.exif_transpose(imagen).convert("RGB")
        imagen.thumbnail((1600, 1600))
        salida = io.BytesIO()
        imagen.save(salida, format="JPEG", quality=80, optimize=True)
        datos = salida.getvalue()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=400, detail="La foto del tablero no es una imagen válida.")
    return base64.b64encode(datos).decode("ascii")


def _marcas_del_dni(cursor, dni: str, desde: Optional[date] = None,
                    hasta: Optional[date] = None) -> list[dict[str, Any]]:
    """Lee las marcas de un chofer (sin la selfie) en el rango de fechas Lima."""
    condiciones = ["m.dni = %s"]
    parametros: list[Any] = [dni]
    if desde is not None:
        inicio = datetime.combine(desde, time.min, tzinfo=TZ_LIMA).astimezone(timezone.utc)
        condiciones.append("m.fecha_hora >= %s")
        parametros.append(inicio)
    if hasta is not None:
        fin = datetime.combine(hasta + timedelta(days=1), time.min, tzinfo=TZ_LIMA).astimezone(timezone.utc)
        condiciones.append("m.fecha_hora < %s")
        parametros.append(fin)
    cursor.execute(
        "SELECT m.id, m.dni, COALESCE(NULLIF(BTRIM(m.chofer_nombre), ''), c.nombres, ''), "
        "       m.fecha_hora, m.fecha_hora_cliente, m.latitud, m.longitud, m.precision_gps, "
        "       m.ubicacion_id, COALESCE(m.ubicacion_nombre, ''), m.distancia_metros, "
        "       m.radio_metros, m.similitud_facial, m.verificado_facial, m.clave_cliente, "
        "       COALESCE(m.placa, ''), COALESCE(m.actividad, ''), "
        "       (COALESCE(m.foto_tablero_base64, '') <> ''), "
        "       COALESCE(m.tablero_obligatorio, TRUE) "
        "FROM asistencia_marcaciones m "
        "LEFT JOIN choferes c ON BTRIM(c.dni) = m.dni "
        "WHERE " + " AND ".join(condiciones) +
        " ORDER BY m.fecha_hora ASC, m.id ASC",
        tuple(parametros),
    )
    marcas = []
    for r in cursor.fetchall():
        marcas.append({
            "id": int(r[0]),
            "dni": str(r[1] or "").strip(),
            "nombre": str(r[2] or "").strip(),
            "fecha_hora": r[3],
            "fecha_hora_cliente": r[4],
            "latitud": _a_float(r[5]),
            "longitud": _a_float(r[6]),
            "precision_gps": _a_float(r[7]),
            "ubicacion_id": int(r[8]) if r[8] is not None else None,
            "ubicacion_nombre": str(r[9] or "").strip(),
            "distancia_metros": _a_float(r[10]),
            "radio_metros": _a_float(r[11]),
            "similitud_facial": _a_float(r[12]),
            "verificado_facial": bool(r[13]),
            "clave_cliente": r[14],
            "placa": str(r[15] or "").strip(),
            "actividad": str(r[16] or "").strip(),
            "tiene_tablero": bool(r[17]),
            "tablero_obligatorio": bool(r[18]),
        })
    return marcas


def _resumenes_por_dia(marcas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Agrupa las marcas por día (hora de Perú) y aplica la regla:
    llegada = primera marca; salida = última marca solo si hay 2 o más."""
    grupos: dict[date, list[dict[str, Any]]] = {}
    for m in marcas:
        fh = m.get("fecha_hora")
        if not isinstance(fh, datetime):
            continue
        grupos.setdefault(_fecha_lima(fh), []).append(m)

    resumenes = []
    for dia in sorted(grupos.keys()):
        lista = sorted(grupos[dia], key=lambda x: (x["fecha_hora"], x["id"]))
        primera, ultima = lista[0], lista[-1]
        total = len(lista)
        minutos = None
        if total >= 2:
            segundos = (ultima["fecha_hora"] - primera["fecha_hora"]).total_seconds()
            minutos = int(max(0, round(segundos / 60.0)))
        placas_dia = sorted({str(m.get("placa") or "").strip() for m in lista
                             if str(m.get("placa") or "").strip()})
        placa_dia = " / ".join(placas_dia) if placas_dia else None
        actividades_dia = sorted({str(m.get("actividad") or "").strip() for m in lista
                                  if str(m.get("actividad") or "").strip()})
        actividad_dia = " / ".join(actividades_dia) if actividades_dia else None
        tableros = sum(1 for m in lista if m.get("tiene_tablero"))
        marcas_dia = []
        for m in lista:
            marcas_dia.append({
                "id": m["id"],
                "hora": _hora_texto(m["fecha_hora"]),
                "fecha_hora": _iso(m["fecha_hora"]),
                "ubicacion_id": m["ubicacion_id"],
                "ubicacion_nombre": m["ubicacion_nombre"],
                "latitud": m["latitud"],
                "longitud": m["longitud"],
                "precision_gps": m["precision_gps"],
                "distancia_metros": m["distancia_metros"],
                "radio_metros": m["radio_metros"],
                "similitud_facial": m["similitud_facial"],
                "verificado_facial": m["verificado_facial"],
                "placa": m.get("placa") or "",
                "actividad": m.get("actividad") or "",
                "tiene_tablero": bool(m.get("tiene_tablero")),
                "tablero_obligatorio": bool(m.get("tablero_obligatorio", True)),
            })
        resumenes.append({
            "fecha": dia.isoformat(),
            "fecha_texto": _fecha_texto(dia),
            "llegada": _hora_texto(primera["fecha_hora"]),
            "salida": _hora_texto(ultima["fecha_hora"]) if total >= 2 else None,
            "primera_fecha_hora": _iso(primera["fecha_hora"]),
            "ultima_fecha_hora": _iso(ultima["fecha_hora"]),
            "total_marcas": total,
            "minutos": minutos,
            "duracion_texto": _duracion_texto(minutos),
            "tiene_salida": total >= 2,
            "placa": placa_dia,
            "placa_pendiente": bool(total > 0 and not placas_dia),
            "actividad": actividad_dia,
            "actividad_pendiente": bool(total > 0 and not actividades_dia),
            "tableros": tableros,
            "tablero_pendiente": any(
                bool(m.get("tablero_obligatorio", True)) and not m.get("tiene_tablero")
                for m in lista
            ),
            "marcas": marcas_dia,
        })
    return resumenes


def _resumen_dia_de(cursor, dni: str, dia: date) -> Optional[dict[str, Any]]:
    marcas = _marcas_del_dni(cursor, dni, dia, dia)
    resumenes = _resumenes_por_dia(marcas)
    return resumenes[-1] if resumenes else None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@router.get("/estado/")
async def asistencia_estado():
    """Comprobación rápida para la app y para el administrador."""
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        cursor = conn.cursor()
        _asegurar_esquema(cursor, conn)
        cursor.execute("SELECT COUNT(*) FROM asistencia_biometria")
        fotos = int(cursor.fetchone()[0] or 0)
        cursor.execute("SELECT COUNT(*) FROM asistencia_marcaciones")
        marcas = int(cursor.fetchone()[0] or 0)
        ubis = _geocercas(cursor, solo_activas=True)
        return {
            "ok": True,
            "fotos_referencia": fotos,
            "marcaciones": marcas,
            "ubicaciones_activas": len(ubis),
            "umbral_facial": UMBRAL_FACIAL,
            "servidor_ahora": _iso(_ahora_lima()),
        }
    finally:
        liberar_conexion(conn)


@router.get("/choferes/")
async def asistencia_choferes():
    """Choferes activos (para la pantalla de selección) y geocercas activas."""
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        cursor = conn.cursor()
        _asegurar_esquema(cursor, conn)
        vehiculos = _vehiculos_operativos(cursor)
        placas_por_norm = {_normalizar_placa(v["placa"]): v["placa"] for v in vehiculos}
        cursor.execute(
            "SELECT BTRIM(c.dni), COALESCE(c.nombres, ''), COALESCE(c.movil_asignado, ''), "
            "       (b.dni IS NOT NULL) AS tiene_foto, b.actualizado_en, "
            "       COALESCE(c.es_descansero, FALSE) "
            "FROM choferes c "
            "LEFT JOIN asistencia_biometria b ON b.dni = BTRIM(c.dni) "
            "WHERE LOWER(BTRIM(COALESCE(c.estado, ''))) = 'activo' "
            "ORDER BY COALESCE(c.nombres, ''), BTRIM(c.dni)"
        )
        choferes = []
        for r in cursor.fetchall():
            movil = str(r[2] or "").strip()
            parte_movil = movil.split("|")[0].strip()
            choferes.append({
                "dni": str(r[0] or "").strip(),
                "nombre": str(r[1] or "").strip(),
                "movil": movil,
                "placa_asignada": placas_por_norm.get(_normalizar_placa(parte_movil), ""),
                "tiene_foto": bool(r[3]),
                "foto_actualizada": _iso(r[4]) if r[3] else None,
                "descansero": bool(r[5]),
            })
        ubis = _geocercas(cursor, solo_activas=True)
        ahora = _ahora_lima()
        return {
            "choferes": choferes,
            "ubicaciones": ubis,
            "vehiculos": vehiculos,
            "umbral_facial": UMBRAL_FACIAL,
            "radio_defecto_metros": RADIO_DEFECTO_M,
            "servidor_ahora": ahora.isoformat(),
            "servidor_fecha": ahora.date().isoformat(),
            "servidor_hora": ahora.strftime("%H:%M:%S"),
        }
    finally:
        liberar_conexion(conn)


@router.get("/unidades-libres/")
async def asistencia_unidades_libres(dni: str = "", fecha: str = ""):
    """Unidades operativas que aún no han sido tomadas en la jornada del día.

    Unidad tomada = tiene cualquier marca de ese día con su placa (aunque su
    chofer ya haya marcado salida). Los choferes descanseros escogen entre
    estas unidades y el servidor vuelve a validar al guardar la placa.
    """
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        cursor = conn.cursor()
        _asegurar_esquema(cursor, conn)
        dni_txt = _limpiar_dni(dni)
        if not dni_txt:
            raise HTTPException(status_code=400, detail="Falta el DNI del chofer.")
        chofer = _chofer_activo(cursor, dni_txt)
        if not chofer:
            raise HTTPException(status_code=404, detail="El chofer no está activo o no existe.")
        hoy = _ahora_lima().date()
        dia = hoy
        if fecha and str(fecha).strip():
            try:
                dia = date.fromisoformat(str(fecha).strip()[:10])
            except Exception:
                raise HTTPException(
                    status_code=400,
                    detail="La fecha no es válida. Use el formato AAAA-MM-DD.")
        if dia > hoy:
            raise HTTPException(status_code=400,
                                detail="No se puede consultar una fecha futura.")
        vehiculos = _vehiculos_operativos(cursor)
        tomadas = _unidades_tomadas(cursor, dia)
        libres = [v for v in vehiculos if _normalizar_placa(v["placa"]) not in tomadas]
        ahora = _ahora_lima()
        return {
            "ok": True,
            "dni": dni_txt,
            "fecha": dia.isoformat(),
            "fecha_texto": _fecha_texto(dia),
            "descansero": bool(chofer.get("descansero")),
            "vehiculos": libres,
            "total_operativas": len(vehiculos),
            "unidades_libres": len(libres),
            "servidor_ahora": ahora.isoformat(),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="No se pudieron consultar las unidades libres: %s" % e)
    finally:
        liberar_conexion(conn)


@router.post("/dispositivo/")
async def asistencia_dispositivo(datos: DispositivoDatos):
    """Vincula el celular del chofer con su unidad o con el propio chofer.

    - Unidad con celular fijo: el primer celular que ingresa queda vinculado
      a esa unidad.
    - Unidad con celular personal (por ejemplo, Habansé): el primer celular
      del chofer queda vinculado a su DNI.
    - Un celular distinto se rechaza con 403 hasta que el administrador libere
      el vínculo desde Flota.
    """
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        cursor = conn.cursor()
        _asegurar_esquema(cursor, conn)
        dni = _limpiar_dni(datos.dni)
        if not dni:
            raise HTTPException(status_code=400, detail="Falta el DNI del chofer.")
        chofer = _chofer_activo(cursor, dni)
        if not chofer:
            raise HTTPException(status_code=404, detail="El chofer no está activo o no existe.")
        descansero = bool(chofer.get("descansero"))
        device_id = str(datos.device_id or "").strip()[:128]
        if not device_id:
            raise HTTPException(status_code=400, detail="No se pudo identificar el celular.")

        movil = str(chofer.get("movil") or "").strip()
        parte = movil.split("|")[0].strip()
        placa = _placa_operativa(cursor, parte) if parte else None
        modo = "Chofer"
        if placa:
            cursor.execute(
                "SELECT COALESCE(celular_modo, 'Unidad') FROM flota_vehiculos "
                "WHERE BTRIM(placa) = BTRIM(%s) LIMIT 1",
                (placa,),
            )
            r = cursor.fetchone()
            valor = str(r[0] or "Unidad").strip().lower() if r else "unidad"
            modo = "Chofer" if valor in ("chofer", "personal", "persona") else "Unidad"

        nuevo = False
        if modo == "Chofer":
            cursor.execute(
                "SELECT COALESCE(dispositivo_app_id, '') FROM choferes "
                "WHERE BTRIM(dni) = %s LIMIT 1",
                (dni,),
            )
            actual = str((cursor.fetchone() or [""])[0] or "").strip()
            if actual and actual != device_id:
                raise HTTPException(
                    status_code=403,
                    detail="Este celular no está autorizado para este chofer. "
                           "Usa el celular registrado o pide al administrador que libere el celular.",
                )
            cursor.execute(
                "SELECT dni, nombres FROM choferes WHERE dispositivo_app_id = %s "
                "AND BTRIM(dni) <> %s LIMIT 1",
                (device_id, dni),
            )
            otro = cursor.fetchone()
            if otro:
                raise HTTPException(
                    status_code=409,
                    detail="Este celular ya está vinculado a otro chofer (%s). "
                           "Pide al administrador que libere el vínculo." % str(otro[1] or otro[0]),
                )
            if not actual:
                cursor.execute(
                    "UPDATE choferes SET dispositivo_app_id = %s, "
                    "dispositivo_registrado_en = now() WHERE BTRIM(dni) = %s",
                    (device_id, dni),
                )
                nuevo = True
        else:
            cursor.execute(
                "SELECT COALESCE(dispositivo_app_id, '') FROM flota_vehiculos "
                "WHERE BTRIM(placa) = BTRIM(%s) LIMIT 1",
                (placa,),
            )
            actual = str((cursor.fetchone() or [""])[0] or "").strip()
            if actual and actual != device_id:
                raise HTTPException(
                    status_code=403,
                    detail="Este celular no es el autorizado para la unidad %s. "
                           "Usa el celular registrado o pide al administrador que libere el vínculo." % placa,
                )
            cursor.execute(
                "SELECT placa FROM flota_vehiculos WHERE dispositivo_app_id = %s "
                "AND BTRIM(placa) <> BTRIM(%s) LIMIT 1",
                (device_id, placa),
            )
            otra = cursor.fetchone()
            if otra:
                raise HTTPException(
                    status_code=409,
                    detail="Este celular ya está vinculado a la unidad %s. "
                           "Pide al administrador que libere el vínculo." % str(otra[0]),
                )
            if not actual:
                cursor.execute(
                    "UPDATE flota_vehiculos SET dispositivo_app_id = %s, "
                    "dispositivo_registrado_en = now() WHERE BTRIM(placa) = BTRIM(%s)",
                    (device_id, placa),
                )
                nuevo = True
        # Un chofer descansero no recibe placa automática: escoge su unidad
        # libre después de la llegada. Su vínculo de celular sigue las reglas
        # generales (unidad o chofer, según la configuración).
        placa_auto = None if descansero else placa
        placa_actualizadas = 0
        if placa_auto:
            inicio_dia = datetime.combine(
                _ahora_lima().date(), time.min, tzinfo=TZ_LIMA
            ).astimezone(timezone.utc)
            fin_dia = inicio_dia + timedelta(days=1)
            cursor.execute(
                "UPDATE asistencia_marcaciones SET placa = %s "
                "WHERE dni = %s AND fecha_hora >= %s AND fecha_hora < %s "
                "  AND COALESCE(BTRIM(placa), '') = ''",
                (placa_auto, dni, inicio_dia, fin_dia),
            )
            placa_actualizadas = int(cursor.rowcount or 0)
        conn.commit()
        return {
            "ok": True,
            "dni": dni,
            "placa": placa_auto,
            "celular_modo": modo,
            "dispositivo_nuevo": nuevo,
            "placa_actualizadas": placa_actualizadas,
            "descansero": descansero,
            "servidor_ahora": _iso(_ahora_lima()),
        }
    except HTTPException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        raise HTTPException(status_code=500, detail="No se pudo validar el celular: %s" % e)
    finally:
        liberar_conexion(conn)


@router.get("/referencias/")
async def asistencia_referencias():
    """Fotos carnet sincronizadas de los choferes activos.

    La app las usa para construir, en el propio teléfono, las plantillas de
    reconocimiento facial. No se devuelven fotos de choferes inactivos.
    """
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        cursor = conn.cursor()
        _asegurar_esquema(cursor, conn)
        cursor.execute(
            "SELECT BTRIM(c.dni), COALESCE(c.nombres, ''), b.foto_base64, b.foto_mime, "
            "       COALESCE(b.foto_sha256, ''), b.actualizado_en, "
            "       COALESCE(x.selfies, ARRAY[]::text[]) "
            "FROM choferes c "
            "JOIN asistencia_biometria b ON b.dni = BTRIM(c.dni) "
            "LEFT JOIN LATERAL ("
            "    SELECT array_agg(s.selfie_base64 ORDER BY s.fecha_hora DESC, s.id DESC) AS selfies "
            "    FROM ("
            "        SELECT m.selfie_base64, m.fecha_hora, m.id "
            "        FROM asistencia_marcaciones m "
            "        WHERE BTRIM(m.dni) = BTRIM(c.dni) "
            "          AND m.verificado_facial = TRUE "
            "          AND COALESCE(m.selfie_base64, '') <> '' "
            "          AND COALESCE(m.similitud_facial, 0) >= 0.50 "
            "        ORDER BY m.fecha_hora DESC, m.id DESC "
            "        LIMIT 2"
            "    ) s"
            ") x ON TRUE "
            "WHERE LOWER(BTRIM(COALESCE(c.estado, ''))) = 'activo' "
            "ORDER BY COALESCE(c.nombres, ''), BTRIM(c.dni)"
        )
        refs = []
        for r in cursor.fetchall():
            refs.append({
                "dni": str(r[0] or "").strip(),
                "nombre": str(r[1] or "").strip(),
                "foto_base64": r[2] or "",
                "foto_mime": r[3] or "image/jpeg",
                "sha256": str(r[4] or ""),
                "actualizado_en": _iso(r[5]),
                "selfies_extra": list(r[6] or []),
            })
        return {
            "referencias": refs,
            "umbral_facial": UMBRAL_FACIAL,
            "servidor_ahora": _iso(_ahora_lima()),
        }
    finally:
        liberar_conexion(conn)


@router.post("/marcar/")
async def asistencia_marcar(datos: MarcaDatos):
    """Registra una marca de asistencia con GPS + selfie verificada."""
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        cursor = conn.cursor()
        _asegurar_esquema(cursor, conn)

        dni = _limpiar_dni(datos.dni)
        if not dni:
            raise HTTPException(status_code=400, detail="Falta el DNI del chofer.")
        chofer = _chofer_activo(cursor, dni)
        if not chofer:
            raise HTTPException(status_code=404, detail="El chofer no está activo o no existe.")

        cursor.execute("SELECT 1 FROM asistencia_biometria WHERE dni = %s", (dni,))
        if not cursor.fetchone():
            raise HTTPException(
                status_code=403,
                detail="Este chofer no tiene Foto Carnet sincronizada para el reconocimiento facial. "
                       "Pida al administrador que la sincronice desde Configuración General de Flota.")

        lat = _a_float(datos.latitud)
        lon = _a_float(datos.longitud)
        if lat is None or lon is None or not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise HTTPException(status_code=400, detail="Las coordenadas GPS no son válidas.")

        if not datos.verificado_facial:
            raise HTTPException(status_code=400, detail="La marcación requiere verificación facial.")
        sim = _a_float(datos.similitud_facial, None)
        if sim is None:
            raise HTTPException(status_code=400, detail="Falta el resultado del reconocimiento facial.")
        if sim < UMBRAL_FACIAL:
            raise HTTPException(status_code=400, detail="El reconocimiento facial no alcanzó el mínimo requerido.")

        # Idempotencia: si la app reintenta con la misma clave, no duplica la marca.
        clave = str(datos.clave_cliente or "").strip()[:100] or None
        existente = None
        if clave:
            cursor.execute(
                "SELECT id, dni FROM asistencia_marcaciones WHERE clave_cliente = %s", (clave,))
            r = cursor.fetchone()
            if r:
                existente = (int(r[0]), str(r[1] or "").strip())

        if existente:
            dia = _ahora_lima().date()
            resumen = _resumen_dia_de(cursor, existente[1], dia)
            total = (resumen or {}).get("total_marcas", 1)
            return {
                "ok": True, "duplicada": True, "id": existente[0],
                "tipo": "llegada" if total <= 1 else "salida",
                "resumen_dia": resumen, "servidor_ahora": _iso(_ahora_lima()),
            }

        # Geocerca: debe estar dentro del radio de la ubicación más cercana.
        ubis = _geocercas(cursor, solo_activas=True)
        if not ubis:
            raise HTTPException(
                status_code=400,
                detail="No hay ubicaciones autorizadas configuradas. "
                       "Pida al administrador que las configure en Configuración General de Flota.")
        mejor = None
        for u in ubis:
            d = _haversine(lat, lon, u["latitud"], u["longitud"])
            if mejor is None or d < mejor[0]:
                mejor = (d, u)
        distancia, ubicacion = mejor
        if distancia > float(ubicacion["radio_metros"]) + 0.01:
            raise HTTPException(
                status_code=400,
                detail="Fuera de la zona permitida. Estás a %.0f m de «%s» (máximo %.0f m)."
                       % (distancia, ubicacion["nombre"], float(ubicacion["radio_metros"])))

        selfie_b64, selfie_mime = _procesar_selfie(datos.selfie_base64)

        fh_cliente = None
        if datos.fecha_hora_cliente:
            try:
                texto = str(datos.fecha_hora_cliente).strip().replace("Z", "+00:00")
                fh_cliente = datetime.fromisoformat(texto)
                if fh_cliente.tzinfo is None:
                    fh_cliente = fh_cliente.replace(tzinfo=timezone.utc)
            except Exception:
                fh_cliente = None

        ahora = datetime.now(timezone.utc)
        dia = _fecha_lima(ahora)
        placa = None
        placa_enviada = str(datos.placa or "").strip()
        if placa_enviada:
            placa = _placa_operativa(cursor, placa_enviada)
            if not placa:
                raise HTTPException(
                    status_code=400,
                    detail="La placa seleccionada no está registrada como unidad operativa.")
        else:
            # La placa se elige una vez al día, después de la llegada. Las
            # marcas siguientes del mismo día (por ejemplo la salida) la
            # heredan automáticamente.
            inicio_dia = datetime.combine(dia, time.min, tzinfo=TZ_LIMA).astimezone(timezone.utc)
            fin_dia = inicio_dia + timedelta(days=1)
            cursor.execute(
                "SELECT placa FROM asistencia_marcaciones "
                "WHERE dni = %s AND fecha_hora >= %s AND fecha_hora < %s "
                "  AND COALESCE(BTRIM(placa), '') <> '' "
                "ORDER BY fecha_hora DESC, id DESC LIMIT 1",
                (dni, inicio_dia, fin_dia),
            )
            r_placa = cursor.fetchone()
            if r_placa and str(r_placa[0] or "").strip():
                placa = str(r_placa[0]).strip()
        actividad = None
        actividad_enviada = str(datos.actividad or "").strip()
        if actividad_enviada:
            actividad = _actividad_canonica(actividad_enviada)
            if not actividad:
                raise HTTPException(
                    status_code=400,
                    detail="La actividad debe ser Despacho o Producción.")
        else:
            # La actividad de la jornada también se hereda en las marcas
            # siguientes del mismo día (por ejemplo la salida).
            inicio_dia = datetime.combine(dia, time.min, tzinfo=TZ_LIMA).astimezone(timezone.utc)
            fin_dia = inicio_dia + timedelta(days=1)
            cursor.execute(
                "SELECT actividad FROM asistencia_marcaciones "
                "WHERE dni = %s AND fecha_hora >= %s AND fecha_hora < %s "
                "  AND COALESCE(BTRIM(actividad), '') <> '' "
                "ORDER BY fecha_hora DESC, id DESC LIMIT 1",
                (dni, inicio_dia, fin_dia),
            )
            r_act = cursor.fetchone()
            if r_act and str(r_act[0] or "").strip():
                actividad = str(r_act[0]).strip()
        precision = _a_float(datos.precision_gps, None)
        try:
            if precision is not None:
                precision = max(0.0, min(99999.0, precision))
        except Exception:
            precision = None

        try:
            cursor.execute(
                "INSERT INTO asistencia_marcaciones "
                "(dni, chofer_nombre, fecha_hora, fecha_hora_cliente, latitud, longitud, "
                " precision_gps, ubicacion_id, ubicacion_nombre, distancia_metros, radio_metros, "
                " selfie_base64, selfie_mime, similitud_facial, verificado_facial, clave_cliente, "
                " placa, actividad) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE, %s, %s, %s) "
                "RETURNING id",
                (dni, chofer["nombre"], ahora, fh_cliente, lat, lon, precision,
                 ubicacion["id"], ubicacion["nombre"], round(distancia, 2),
                 round(float(ubicacion["radio_metros"]), 2), selfie_b64, selfie_mime,
                 round(float(sim), 5), clave, placa, actividad),
            )
            nuevo_id = int(cursor.fetchone()[0])
            conn.commit()
        except Exception as e:
            try:
                conn.rollback()
            except Exception:
                pass
            # Reintento simultáneo con la misma clave: devolver la ya guardada.
            if clave:
                try:
                    cursor.execute(
                        "SELECT id FROM asistencia_marcaciones WHERE clave_cliente = %s", (clave,))
                    r = cursor.fetchone()
                    if r:
                        dia = _ahora_lima().date()
                        resumen = _resumen_dia_de(cursor, dni, dia)
                        total = (resumen or {}).get("total_marcas", 1)
                        return {"ok": True, "duplicada": True, "id": int(r[0]),
                                "tipo": "llegada" if total <= 1 else "salida",
                                "resumen_dia": resumen,
                                "servidor_ahora": _iso(_ahora_lima())}
                except Exception:
                    pass
            raise HTTPException(status_code=500, detail="No se pudo guardar la marcación: %s" % e)

        dia = _fecha_lima(ahora)
        resumen = _resumen_dia_de(cursor, dni, dia)
        total = (resumen or {}).get("total_marcas", 1)
        return {
            "ok": True,
            "duplicada": False,
            "id": nuevo_id,
            "tipo": "llegada" if total <= 1 else "salida",
            "resumen_dia": resumen,
            "ubicacion": {
                "id": ubicacion["id"], "nombre": ubicacion["nombre"],
                "distancia_metros": round(distancia, 2),
                "radio_metros": round(float(ubicacion["radio_metros"]), 2),
            },
            "similitud_facial": round(float(sim), 5),
            "servidor_ahora": _iso(_ahora_lima()),
        }
    except HTTPException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        raise HTTPException(status_code=500, detail="Error registrando la marcación: %s" % e)
    finally:
        liberar_conexion(conn)


@router.post("/placa/")
async def asistencia_placa(datos: PlacaDatos):
    """Guarda la placa de la unidad elegida para la jornada.

    Se elige una sola vez al día, después de registrar la llegada. La placa
    queda aplicada a todas las marcas de ese día y las marcas siguientes la
    heredan automáticamente. Si ya se eligió una placa distinta el mismo día
    responde 409 para no cambiarla desde la app.
    """
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        cursor = conn.cursor()
        _asegurar_esquema(cursor, conn)
        dni = _limpiar_dni(datos.dni)
        if not dni:
            raise HTTPException(status_code=400, detail="Falta el DNI del chofer.")
        chofer = _chofer_activo(cursor, dni)
        if not chofer:
            raise HTTPException(status_code=404, detail="El chofer no está activo o no existe.")

        placa = _placa_operativa(cursor, datos.placa)
        if not placa:
            raise HTTPException(
                status_code=400,
                detail="La placa seleccionada no está registrada como unidad operativa.")

        hoy = _ahora_lima().date()
        dia = hoy
        if datos.fecha and str(datos.fecha).strip():
            try:
                dia = date.fromisoformat(str(datos.fecha).strip()[:10])
            except Exception:
                raise HTTPException(
                    status_code=400,
                    detail="La fecha no es válida. Use el formato AAAA-MM-DD.")
        if dia > hoy:
            raise HTTPException(
                status_code=400,
                detail="No se puede asignar una placa a una fecha futura.")

        inicio = datetime.combine(dia, time.min, tzinfo=TZ_LIMA).astimezone(timezone.utc)
        fin = inicio + timedelta(days=1)
        cursor.execute(
            "SELECT COUNT(*), "
            "       COALESCE(string_agg(DISTINCT NULLIF(BTRIM(placa), ''), ', '), '') "
            "FROM asistencia_marcaciones "
            "WHERE dni = %s AND fecha_hora >= %s AND fecha_hora < %s",
            (dni, inicio, fin),
        )
        r = cursor.fetchone()
        total = int(r[0] or 0)
        existentes = [x.strip() for x in str(r[1] or "").split(",") if x.strip()]
        if total == 0:
            raise HTTPException(
                status_code=400,
                detail="No hay una llegada registrada ese día para este chofer.")
        otras = [p for p in existentes
                 if _normalizar_placa(p) != _normalizar_placa(placa)]
        if otras:
            raise HTTPException(
                status_code=409,
                detail="La placa de ese día ya fue registrada; solo se puede elegir una vez al día.")

        # Los choferes descanseros solo pueden tomar unidades que aún no hayan
        # sido usadas ese día por otro chofer. Si la unidad ya es suya (reintento
        # del mismo día), se permite la operación idempotente.
        ya_es_su_placa = any(
            _normalizar_placa(p) == _normalizar_placa(placa) for p in existentes)
        if bool(chofer.get("descansero")) and not ya_es_su_placa:
            tomadas = _unidades_tomadas(cursor, dia)
            dueno = _unidad_tomada_por_otro(tomadas, placa, dni)
            if dueno:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "La unidad %s ya fue tomada hoy por %s. Los choferes "
                        "descanseros solo pueden elegir unidades libres; elige "
                        "otra unidad." % (
                            placa,
                            dueno.get("nombre") or dueno.get("dni") or "otro chofer")))

        cursor.execute(
            "UPDATE asistencia_marcaciones SET placa = %s "
            "WHERE dni = %s AND fecha_hora >= %s AND fecha_hora < %s "
            "  AND COALESCE(BTRIM(placa), '') = ''",
            (placa, dni, inicio, fin),
        )
        actualizadas = int(cursor.rowcount or 0)
        conn.commit()
        resumen = _resumen_dia_de(cursor, dni, dia)
        return {
            "ok": True,
            "dni": dni,
            "placa": placa,
            "actualizadas": actualizadas,
            "resumen_dia": resumen,
            "servidor_ahora": _iso(_ahora_lima()),
        }
    except HTTPException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        raise HTTPException(status_code=500, detail="No se pudo guardar la placa: %s" % e)
    finally:
        liberar_conexion(conn)


@router.post("/actividad/")
async def asistencia_actividad(datos: ActividadDatos):
    """Guarda la actividad de la jornada: «Despacho» o «Producción».

    Se elige una sola vez al día, después de la placa. La actividad queda
    aplicada a todas las marcas del día y las marcas siguientes la heredan.
    Si ya se eligió una actividad distinta el mismo día responde 409.
    """
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        cursor = conn.cursor()
        _asegurar_esquema(cursor, conn)
        dni = _limpiar_dni(datos.dni)
        if not dni:
            raise HTTPException(status_code=400, detail="Falta el DNI del chofer.")
        if not _chofer_activo(cursor, dni):
            raise HTTPException(status_code=404, detail="El chofer no está activo o no existe.")

        actividad = _actividad_canonica(datos.actividad)
        if not actividad:
            raise HTTPException(
                status_code=400,
                detail="La actividad debe ser Despacho o Producción.")

        hoy = _ahora_lima().date()
        dia = hoy
        if datos.fecha and str(datos.fecha).strip():
            try:
                dia = date.fromisoformat(str(datos.fecha).strip()[:10])
            except Exception:
                raise HTTPException(
                    status_code=400,
                    detail="La fecha no es válida. Use el formato AAAA-MM-DD.")
        if dia > hoy:
            raise HTTPException(
                status_code=400,
                detail="No se puede asignar una actividad a una fecha futura.")

        inicio = datetime.combine(dia, time.min, tzinfo=TZ_LIMA).astimezone(timezone.utc)
        fin = inicio + timedelta(days=1)
        cursor.execute(
            "SELECT COUNT(*), "
            "       COALESCE(string_agg(DISTINCT NULLIF(BTRIM(actividad), ''), ', '), '') "
            "FROM asistencia_marcaciones "
            "WHERE dni = %s AND fecha_hora >= %s AND fecha_hora < %s",
            (dni, inicio, fin),
        )
        r = cursor.fetchone()
        total = int(r[0] or 0)
        existentes = [x.strip() for x in str(r[1] or "").split(",") if x.strip()]
        if total == 0:
            raise HTTPException(
                status_code=400,
                detail="No hay una llegada registrada ese día para este chofer.")
        otras = [a for a in existentes if _actividad_canonica(a) != actividad]
        if otras:
            raise HTTPException(
                status_code=409,
                detail="La actividad de ese día ya fue registrada; solo se puede elegir una vez al día.")

        cursor.execute(
            "UPDATE asistencia_marcaciones SET actividad = %s "
            "WHERE dni = %s AND fecha_hora >= %s AND fecha_hora < %s "
            "  AND COALESCE(BTRIM(actividad), '') = ''",
            (actividad, dni, inicio, fin),
        )
        actualizadas = int(cursor.rowcount or 0)
        conn.commit()
        resumen = _resumen_dia_de(cursor, dni, dia)
        return {
            "ok": True,
            "dni": dni,
            "actividad": actividad,
            "actualizadas": actualizadas,
            "resumen_dia": resumen,
            "servidor_ahora": _iso(_ahora_lima()),
        }
    except HTTPException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        raise HTTPException(status_code=500, detail="No se pudo guardar la actividad: %s" % e)
    finally:
        liberar_conexion(conn)


@router.post("/tablero/")
async def asistencia_tablero(datos: TableroDatos):
    """Guarda la foto del tablero de una marca (evidencia de kilometraje)."""
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        cursor = conn.cursor()
        _asegurar_esquema(cursor, conn)
        dni = _limpiar_dni(datos.dni)
        if not dni:
            raise HTTPException(status_code=400, detail="Falta el DNI del chofer.")
        if not _chofer_activo(cursor, dni):
            raise HTTPException(status_code=404, detail="El chofer no está activo o no existe.")
        if int(datos.id or 0) <= 0:
            raise HTTPException(status_code=400, detail="Falta identificar la marca de asistencia.")
        cursor.execute(
            "SELECT BTRIM(dni), fecha_hora, COALESCE(foto_tablero_base64, '') "
            "FROM asistencia_marcaciones WHERE id = %s",
            (int(datos.id),),
        )
        r = cursor.fetchone()
        if not r or str(r[0] or "").strip() != dni:
            raise HTTPException(
                status_code=404,
                detail="No se encontró la marca de asistencia para este chofer.")
        dia = _fecha_lima(r[1])
        if str(r[2] or "").strip():
            resumen = _resumen_dia_de(cursor, dni, dia)
            return {
                "ok": True,
                "id": int(datos.id),
                "ya_registrada": True,
                "resumen_dia": resumen,
                "servidor_ahora": _iso(_ahora_lima()),
            }
        foto = _procesar_foto_tablero(datos.foto_base64)
        cursor.execute(
            "UPDATE asistencia_marcaciones SET foto_tablero_base64 = %s, "
            "       foto_tablero_en = now() "
            "WHERE id = %s AND BTRIM(dni) = %s "
            "  AND COALESCE(foto_tablero_base64, '') = ''",
            (foto, int(datos.id), dni),
        )
        conn.commit()
        resumen = _resumen_dia_de(cursor, dni, dia)
        return {
            "ok": True,
            "id": int(datos.id),
            "ya_registrada": False,
            "resumen_dia": resumen,
            "servidor_ahora": _iso(_ahora_lima()),
        }
    except HTTPException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        raise HTTPException(status_code=500, detail="No se pudo guardar la foto del tablero: %s" % e)
    finally:
        liberar_conexion(conn)


@router.get("/historial/")
async def asistencia_historial(
    dni: str = Query(default=""),
    dias: int = Query(default=30, ge=1, le=366),
):
    """Historial agrupado por día (hora de Perú): primera = llegada,
    última = salida (solo si hay dos o más marcas)."""
    dni = _limpiar_dni(dni)
    if not dni:
        raise HTTPException(status_code=400, detail="Falta el DNI del chofer.")
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        cursor = conn.cursor()
        _asegurar_esquema(cursor, conn)
        cursor.execute(
            "SELECT BTRIM(dni), nombres, COALESCE(movil_asignado, '') "
            "FROM choferes WHERE BTRIM(dni) = %s LIMIT 1", (dni,))
        r = cursor.fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Chofer no encontrado.")
        hoy = _ahora_lima().date()
        desde = hoy - timedelta(days=max(1, int(dias)) - 1)
        marcas = _marcas_del_dni(cursor, dni, desde, hoy)
        resumenes = _resumenes_por_dia(marcas)
        resumenes.reverse()  # el día más reciente primero
        total_marcas = len(marcas)
        total_minutos = sum((d.get("minutos") or 0) for d in resumenes)
        hoy_resumen = None
        for d in resumenes:
            if d["fecha"] == hoy.isoformat():
                hoy_resumen = d
                break
        return {
            "dni": str(r[0] or "").strip(),
            "nombre": str(r[1] or "").strip(),
            "movil": str(r[2] or "").strip(),
            "dias": resumenes,
            "resumen_hoy": hoy_resumen,
            "resumen_periodo": {
                "desde": desde.isoformat(),
                "hasta": hoy.isoformat(),
                "dias_con_marcas": len(resumenes),
                "total_marcas": total_marcas,
                "total_minutos": total_minutos,
                "total_horas": round(total_minutos / 60.0, 2),
            },
            "servidor_ahora": _iso(_ahora_lima()),
            "servidor_fecha": hoy.isoformat(),
            "servidor_hora": _ahora_lima().strftime("%H:%M:%S"),
        }
    finally:
        liberar_conexion(conn)


@router.get("/hoy/")
async def asistencia_hoy(dni: str = Query(default="")):
    """Resumen del día actual (hora de Perú) para un chofer."""
    dni = _limpiar_dni(dni)
    if not dni:
        raise HTTPException(status_code=400, detail="Falta el DNI del chofer.")
    conn = conectar_db()
    if not conn:
        raise HTTPException(status_code=500, detail="Error conectando a la base de datos.")
    try:
        cursor = conn.cursor()
        _asegurar_esquema(cursor, conn)
        hoy = _ahora_lima().date()
        resumen = _resumen_dia_de(cursor, dni, hoy)
        return {
            "dni": dni,
            "resumen_hoy": resumen,
            "servidor_ahora": _iso(_ahora_lima()),
            "servidor_fecha": hoy.isoformat(),
            "servidor_hora": _ahora_lima().strftime("%H:%M:%S"),
        }
    finally:
        liberar_conexion(conn)
