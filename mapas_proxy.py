# -*- coding: utf-8 -*-
"""Proxy de mapas para Planificación de Despacho.

Expone dos operaciones para el escritorio Flota:

  POST /despacho/mapas/geocodificar  -> Photon (HeiGIT)
  POST /despacho/mapas/matriz        -> OpenRouteService (HeiGIT)

La clave ORS_API_KEY vive solo en el entorno de Render. El escritorio se
autentica con el token MAPAS_API_TOKEN enviado en la cabecera X-Mapas-Token.

El resultado se cachea en PostgreSQL para no gastar cuota en el mismo trabajo.
La matriz se divide en bloques de máximo 3,500 combinaciones por solicitud,
que es el límite del plan Standard de OpenRouteService.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

try:
    from conexion import conectar_db, liberar_conexion
except Exception:  # pragma: no cover - permite importar para pruebas unitarias
    conectar_db = None
    liberar_conexion = None


router = APIRouter(prefix="/despacho/mapas", tags=["mapas"])

URL_ORS_MATRIZ = (
    "https://api.heigit.org/openrouteservice/v2/matrix/driving-car")
URL_PHOTON = "https://api.heigit.org/photon/v1/api"
PERFIL_MATRIZ = "driving-car"
LIMITE_ELEMENTOS_MATRIZ = 3500
LADO_BLOQUE_MATRIZ = int(math.isqrt(LIMITE_ELEMENTOS_MATRIZ))  # 59
MAX_PUNTOS_MATRIZ = 500
TIMEOUT_PHOTON = 15
TIMEOUT_MATRIZ = 45
URL_LOCATIONIQ = os.environ.get(
    "LOCATIONIQ_URL", "https://us1.locationiq.com/v1/search").strip()
TIMEOUT_LOCATIONIQ = 20
TTL_GEOCODIFICACION = timedelta(days=14)
TTL_GEOCODIFICACION_LOCATIONIQ = timedelta(hours=48)
TTL_MATRIZ = timedelta(hours=24)
TABLA_CACHE = "mapas_proxy_cache"
SAL_TOKEN_MAPAS = "ControlFlotaMapas|"

# Límites por minuto del plan Standard de HeiGIT.
_LIMITE_POR_MINUTO = {"geocodificar": 100, "matriz": 40, "locationiq": 60}
_USOS_MINUTO = {
    "geocodificar": deque(), "matriz": deque(), "locationiq": deque(),
}
_CANDADO_USOS = threading.Lock()
_CACHE_LISTO = False
_CANDADO_CACHE = threading.Lock()


class ErrorProveedor(Exception):
    """Error controlado del proveedor; no contiene la API key."""


class GeocodificarPeticion(BaseModel):
    direccion: str = Field(min_length=1, max_length=500)
    distrito: str = Field(default="", max_length=200)
    limite: int = Field(default=3, ge=1, le=5)


class MatrizPeticion(BaseModel):
    origenes: list[list[float]]
    destinos: list[list[float]]
    forzar: bool = False


def _ors_key() -> str:
    return str(os.environ.get("ORS_API_KEY", "") or "").strip()


def _locationiq_key() -> str:
    return str(os.environ.get("LOCATIONIQ_API_KEY", "") or "").strip()


def _normalizar(valor: Any) -> str:
    texto = unicodedata.normalize("NFKD", str(valor or ""))
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    texto = "".join(c if c.isalnum() else " " for c in texto.casefold())
    return " ".join(texto.split())


def _construir_consulta(direccion: str, distrito: str) -> str:
    direccion = str(direccion or "").strip()
    distrito = str(distrito or "").strip()
    partes = [direccion]
    texto = _normalizar(direccion)
    if distrito and _normalizar(distrito) not in texto:
        partes.append(distrito)
        texto += " " + _normalizar(distrito)
    if "lima" not in texto:
        partes.append("Lima")
    if "peru" not in texto:
        partes.append("Perú")
    return ", ".join(p for p in partes if p)


def _reservar_llamada(tipo: str, por_segundo: int = 0) -> None:
    """Respeta el límite por minuto y, si se pide, por segundo."""
    limite = _LIMITE_POR_MINUTO[tipo]
    while True:
        with _CANDADO_USOS:
            cola = _USOS_MINUTO[tipo]
            ahora = time.monotonic()
            while cola and ahora - cola[0] >= 60.0:
                cola.popleft()
            espera = 0.0
            if len(cola) >= limite:
                espera = 60.0 - (ahora - cola[0]) + 0.05
            if por_segundo:
                recientes = [t for t in cola if ahora - t < 1.0]
                if len(recientes) >= por_segundo:
                    espera = max(
                        espera, 1.0 - (ahora - recientes[0]) + 0.05)
            if espera <= 0:
                cola.append(ahora)
                return
        time.sleep(max(0.05, min(espera, 2.0)))


def _verificar_token(
        x_mapas_token: str = Header(default="", alias="X-Mapas-Token")):
    """Autenticación de servicio para el escritorio Flota."""
    esperado = str(os.environ.get("MAPAS_API_TOKEN", "") or "").strip()
    if not esperado:
        # Si no se configuró un token independiente, derivamos uno estable de
        # la clave ORS (que permanece solo en Render). Así el escritorio no
        # necesita conocer ni guardar la clave de HeiGIT.
        clave = _ors_key()
        if clave:
            esperado = hashlib.sha256(
                (SAL_TOKEN_MAPAS + clave).encode("utf-8")).hexdigest()
    if not esperado:
        raise HTTPException(
            status_code=503,
            detail="El servicio de mapas no está configurado en el servidor.")
    if not x_mapas_token or not hmac.compare_digest(
            str(x_mapas_token), esperado):
        raise HTTPException(status_code=401, detail="Token de mapas inválido.")
    return True


def _detalle_error(cuerpo: str) -> str:
    try:
        datos = json.loads(cuerpo)
    except Exception:
        return cuerpo[:300]
    if isinstance(datos, list):
        datos = datos[0] if datos else {}
    if isinstance(datos, dict):
        error = datos.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("code") or "")[:400]
        for clave in ("message", "detail", "error", "description"):
            if datos.get(clave):
                return str(datos[clave])[:400]
    return cuerpo[:300]


def _http_json(url: str, *, params: Optional[dict] = None,
               cuerpo: Optional[dict] = None,
               cabeceras: Optional[dict] = None,
               timeout: int = 30) -> Any:
    """Petición JSON con urllib (sin dependencias adicionales)."""
    if params:
        url += "?" + urllib.parse.urlencode(params)
    datos = None
    if cuerpo is not None:
        datos = json.dumps(cuerpo, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=datos, method="POST" if datos is not None else "GET",
        headers=cabeceras or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            texto = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            texto = e.read().decode("utf-8", "replace")
        except Exception:
            texto = ""
        raise ErrorProveedor(
            "HTTP %s: %s" % (e.code, _detalle_error(texto) or e.reason))
    except Exception as e:
        raise ErrorProveedor("No se pudo conectar con el proveedor: %s" % e)
    try:
        return json.loads(texto)
    except Exception:
        raise ErrorProveedor("El proveedor devolvió una respuesta no válida.")


def _parte_unica(texto: str, vistos: set) -> Optional[str]:
    texto = str(texto or "").strip(" ,")
    clave = _normalizar(texto)
    if not texto or not clave or clave in vistos:
        return None
    vistos.add(clave)
    return texto


def _normalizar_lugar(feature: dict) -> Optional[dict]:
    """Convierte una Feature de Photon a un candidato sencillo y estable."""
    props = feature.get("properties") if isinstance(feature, dict) else None
    geom = feature.get("geometry") if isinstance(feature, dict) else None
    if not isinstance(props, dict) or not isinstance(geom, dict):
        return None
    coords = geom.get("coordinates") or []
    if len(coords) < 2:
        return None
    try:
        lon, lat = float(coords[0]), float(coords[1])
    except Exception:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None

    nombre = str(props.get("name") or "").strip()
    calle = str(props.get("street") or "").strip()
    numero = str(props.get("housenumber") or "").strip()
    distrito = str(props.get("district") or "").strip()
    ciudad = str(props.get("city") or props.get("locality") or "").strip()
    condado = str(props.get("county") or "").strip()
    region = str(props.get("state") or "").strip()
    pais = str(props.get("country") or "").strip()
    cp = str(props.get("postcode") or "").strip()
    pais_codigo = str(props.get("countrycode") or "").strip().upper()

    principal = ("%s %s" % (calle, numero)).strip() if calle else nombre
    partes, vistos = [], set()
    if nombre and _normalizar(nombre) not in _normalizar(principal):
        partes.append(_parte_unica(nombre, vistos))
    if principal:
        partes.append(_parte_unica(principal, vistos))
    for extra in (distrito, ciudad, condado, region, pais, cp):
        if extra:
            p = _parte_unica(extra, vistos)
            if p:
                partes.append(p)
    direccion = ", ".join(p for p in partes if p)

    precision = "ROOFTOP" if numero else ("STREET" if calle else "APPROXIMATE")
    componentes = {}
    if calle:
        componentes["route"] = [calle]
    if numero:
        componentes["street_number"] = [numero]
    if distrito:
        componentes["sublocality_level_1"] = [distrito]
    if ciudad:
        componentes["locality"] = [ciudad]
    if condado:
        componentes["administrative_area_level_2"] = [condado]
    if region:
        componentes["administrative_area_level_1"] = [region]
    if pais:
        componentes["country"] = [pais]
    if cp:
        componentes["postal_code"] = [cp]

    return {
        "lat": lat,
        "lng": lon,
        "place_id": "%s:%s" % (
            props.get("osm_type") or "", props.get("osm_id") or ""),
        "direccion_normalizada": direccion,
        "distrito_detectado": distrito or ciudad or condado,
        "precision": precision,
        "partial_match": not bool(numero) if principal else True,
        "confiable": False,
        "torre_verificada": False,
        "componentes": componentes,
        "nombre": nombre,
        "calle": calle,
        "numero": numero,
        "distrito": distrito,
        "ciudad": ciudad,
        "region": region,
        "pais": pais,
        "pais_codigo": pais_codigo,
        "osm_type": props.get("osm_type") or "",
        "osm_id": props.get("osm_id") or "",
        "tipo_lugar": props.get("type") or "",
        "categoria_osm": props.get("osm_key") or "",
        "proveedor": "photon",
    }


def _normalizar_lugar_locationiq(item: dict) -> Optional[dict]:
    """Convierte un resultado de LocationIQ al contrato de Photon/Flota."""
    if not isinstance(item, dict):
        return None
    try:
        lat = float(item.get("lat"))
        lng = float(item.get("lon"))
    except Exception:
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    addr = item.get("address")
    if not isinstance(addr, dict):
        addr = {}
    nombre = str(addr.get("name") or "").strip()
    calle = str(addr.get("road") or "").strip()
    numero = str(addr.get("house_number") or "").strip()
    barrio = str(
        addr.get("suburb") or addr.get("neighbourhood") or "").strip()
    ciudad = str(
        addr.get("city") or addr.get("town") or addr.get("village")
        or "").strip()
    condado = str(addr.get("county") or "").strip()
    distrito = str(
        addr.get("city_district") or addr.get("district") or ciudad
        or addr.get("town") or addr.get("village") or condado or "").strip()
    region = str(addr.get("state") or "").strip()
    pais = str(addr.get("country") or "").strip()
    cp = str(addr.get("postcode") or "").strip()
    pais_codigo = str(addr.get("country_code") or "").strip().upper()
    formateada = str(item.get("display_name") or "").strip()
    if not formateada:
        formateada = " ".join(x for x in (
            (calle + " " + numero).strip(), barrio, distrito, region, pais) if x)

    componentes = {}
    if calle:
        componentes["route"] = [calle]
    if numero:
        componentes["street_number"] = [numero]
    if barrio:
        componentes["neighborhood"] = [barrio]
    if distrito:
        componentes["sublocality_level_1"] = [distrito]
    if ciudad:
        componentes["locality"] = [ciudad]
    if condado:
        componentes["administrative_area_level_2"] = [condado]
    if region:
        componentes["administrative_area_level_1"] = [region]
    if pais:
        componentes["country"] = [pais]
    if cp:
        componentes["postal_code"] = [cp]
    if numero or calle:
        precision = "ROOFTOP" if numero else "STREET"
    else:
        precision = "APPROXIMATE"
    return {
        "lat": lat,
        "lng": lng,
        "place_id": str(item.get("place_id") or ""),
        "direccion_normalizada": formateada,
        "distrito_detectado": distrito,
        "precision": precision,
        "partial_match": not bool(calle and numero),
        "confiable": False,
        "torre_verificada": False,
        "componentes": componentes,
        "nombre": nombre,
        "calle": calle,
        "numero": numero,
        "distrito": distrito,
        "ciudad": ciudad,
        "region": region,
        "pais": pais,
        "pais_codigo": pais_codigo,
        "osm_type": str(item.get("osm_type") or ""),
        "osm_id": str(item.get("osm_id") or ""),
        "tipo_lugar": str(item.get("type") or ""),
        "categoria_osm": str(item.get("class") or ""),
        "proveedor": "locationiq",
    }


def _preparar_cache(conn) -> None:
    global _CACHE_LISTO
    if _CACHE_LISTO:
        return
    with _CANDADO_CACHE:
        if _CACHE_LISTO:
            return
        with conn.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS %s ("
                " cache_key TEXT PRIMARY KEY,"
                " tipo TEXT NOT NULL,"
                " proveedor TEXT NOT NULL,"
                " payload JSONB NOT NULL,"
                " creado_en TIMESTAMPTZ NOT NULL DEFAULT NOW(),"
                " expira_en TIMESTAMPTZ NOT NULL)" % TABLA_CACHE
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_mapas_proxy_cache_expira "
                "ON %s (expira_en)" % TABLA_CACHE)
        conn.commit()
        _CACHE_LISTO = True


def _leer_cache(cache_key: str) -> Any:
    if conectar_db is None:
        return None
    conn = None
    try:
        conn = conectar_db()
        if conn is None:
            return None
        _preparar_cache(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT payload FROM %s "
                "WHERE cache_key = %%s AND expira_en > NOW()" % TABLA_CACHE,
                (cache_key,))
            fila = cur.fetchone()
        return fila[0] if fila else None
    except Exception as e:
        print("[mapas_proxy] no se pudo leer caché: %s" % str(e)[:180])
        return None
    finally:
        if conn is not None and liberar_conexion is not None:
            try:
                liberar_conexion(conn)
            except Exception:
                pass


def _guardar_cache(cache_key: str, tipo: str, payload: Any,
                   ttl: timedelta) -> None:
    if conectar_db is None:
        return
    conn = None
    try:
        conn = conectar_db()
        if conn is None:
            return
        _preparar_cache(conn)
        expira = datetime.now(timezone.utc) + ttl
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO %s "
                "(cache_key, tipo, proveedor, payload, expira_en) "
                "VALUES (%%s, %%s, %%s, %%s::jsonb, %%s) "
                "ON CONFLICT (cache_key) DO UPDATE SET "
                " payload = EXCLUDED.payload,"
                " expira_en = EXCLUDED.expira_en,"
                " creado_en = NOW()" % TABLA_CACHE,
                (cache_key, tipo, "heigit",
                 json.dumps(payload, ensure_ascii=False), expira))
            # Limpieza oportunista: evita acumular matrices viejas en Supabase.
            cur.execute(
                "DELETE FROM %s WHERE expira_en < NOW()" % TABLA_CACHE)
        conn.commit()
    except Exception as e:
        print("[mapas_proxy] no se pudo guardar caché: %s" % str(e)[:180])
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn is not None and liberar_conexion is not None:
            try:
                liberar_conexion(conn)
            except Exception:
                pass


def _hash_payload(payload: Any) -> str:
    texto = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":"))
    return hashlib.sha256(texto.encode("utf-8")).hexdigest()


def _consultar_photon(consulta: str, limite: int) -> list:
    clave = _ors_key()
    if not clave:
        raise ErrorProveedor("ORS_API_KEY no está configurada en el servidor.")
    _reservar_llamada("geocodificar")
    datos = _http_json(
        URL_PHOTON,
        params={"q": consulta, "limit": limite, "countrycode": "PE"},
        cabeceras={
            "Authorization": clave,
            "Accept": "application/json",
            "User-Agent": "ControlFlota-Mapas/1.0",
        },
        timeout=TIMEOUT_PHOTON,
    )
    if not isinstance(datos, dict):
        raise ErrorProveedor("Photon no devolvió una respuesta válida.")
    salida = []
    for feature in datos.get("features") or []:
        try:
            item = _normalizar_lugar(feature)
        except Exception:
            item = None
        if item:
            salida.append(item)
    return salida


def _consultar_locationiq(direccion: str, distrito: str, limite: int) -> list:
    clave = _locationiq_key()
    if not clave:
        raise ErrorProveedor(
            "LocationIQ no está configurado en el servidor.")
    _reservar_llamada("locationiq", por_segundo=2)
    try:
        datos = _http_json(
            URL_LOCATIONIQ,
            params={
                "key": clave,
                "q": _construir_consulta(direccion, distrito),
                "format": "json",
                "addressdetails": 1,
                "normalizeaddress": 1,
                "limit": max(1, min(int(limite), 5)),
                "countrycodes": "pe",
                "accept-language": "es",
            },
            timeout=TIMEOUT_LOCATIONIQ,
        )
    except ErrorProveedor as e:
        # LocationIQ devuelve 404 (Unable to geocode) cuando no hay resultados.
        texto = str(e).lower()
        if "http 404" in texto and (
                "unable to geocode" in texto or "no location" in texto):
            return []
        raise
    if isinstance(datos, dict) and isinstance(datos.get("results"), list):
        datos = datos["results"]
    if not isinstance(datos, list):
        raise ErrorProveedor(
            "LocationIQ no devolvió una respuesta válida.")
    salida = []
    for item in datos[:limite]:
        try:
            normalizado = _normalizar_lugar_locationiq(item)
        except Exception:
            normalizado = None
        if normalizado:
            salida.append(normalizado)
    return salida


def _geocodificar(direccion: str, distrito: str, limite: int) -> dict:
    consulta = _construir_consulta(direccion, distrito)
    clave = _hash_payload({
        "tipo": "photon_geocode_v1", "consulta": _normalizar(consulta),
        "pais": "PE", "limite": int(limite),
    })
    cacheado = _leer_cache(clave)
    if isinstance(cacheado, dict) and isinstance(cacheado.get("resultados"), list):
        return {"consulta": consulta, "resultados": cacheado["resultados"],
                "cache": True}
    resultados = _consultar_photon(consulta, limite)
    _guardar_cache(clave, "geocodificacion", {"resultados": resultados},
                   TTL_GEOCODIFICACION)
    return {"consulta": consulta, "resultados": resultados, "cache": False}


def _geocodificar_locationiq(direccion: str, distrito: str, limite: int) -> dict:
    consulta = _construir_consulta(direccion, distrito)
    clave = _hash_payload({
        "tipo": "locationiq_geocode_v1", "consulta": _normalizar(consulta),
        "pais": "PE", "limite": int(limite),
    })
    cacheado = _leer_cache(clave)
    if isinstance(cacheado, dict) and isinstance(cacheado.get("resultados"), list):
        return {"consulta": consulta, "resultados": cacheado["resultados"],
                "cache": True}
    resultados = _consultar_locationiq(direccion, distrito, limite)
    _guardar_cache(
        clave, "geocodificacion_locationiq", {"resultados": resultados},
        TTL_GEOCODIFICACION_LOCATIONIQ)
    return {"consulta": consulta, "resultados": resultados, "cache": False}


def _validar_puntos(puntos: Any) -> list:
    if not isinstance(puntos, list):
        raise HTTPException(status_code=422, detail="La lista de puntos no es válida.")
    if len(puntos) > MAX_PUNTOS_MATRIZ:
        raise HTTPException(
            status_code=422,
            detail="Máximo %d puntos por lista." % MAX_PUNTOS_MATRIZ)
    salida = []
    for p in puntos:
        if (not isinstance(p, list) or len(p) != 2):
            raise HTTPException(status_code=422, detail="Cada punto debe ser [lat, lng].")
        try:
            lat, lng = float(p[0]), float(p[1])
        except Exception:
            raise HTTPException(status_code=422, detail="Punto con coordenadas no numéricas.")
        if not (math.isfinite(lat) and math.isfinite(lng)):
            raise HTTPException(status_code=422, detail="Punto con coordenadas no finitas.")
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise HTTPException(status_code=422, detail="Punto con coordenadas fuera de rango.")
        salida.append([round(lat, 6), round(lng, 6)])
    return salida


def _matriz_bloque(orig: list, dest: list) -> tuple:
    """Consulta un bloque que cumple el límite de 3,500 pares."""
    clave = _ors_key()
    if not clave:
        raise ErrorProveedor("ORS_API_KEY no está configurada en el servidor.")
    # ORS usa [longitud, latitud].
    locs = [[float(lng), float(lat)] for lat, lng in (orig + dest)]
    cant_o = len(orig)
    cuerpo = {
        "locations": locs,
        "sources": list(range(cant_o)),
        "destinations": list(range(cant_o, cant_o + len(dest))),
        "metrics": ["duration", "distance"],
    }
    _reservar_llamada("matriz")
    datos = _http_json(
        URL_ORS_MATRIZ,
        cuerpo=cuerpo,
        cabeceras={
            "Authorization": clave,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ControlFlota-Mapas/1.0",
        },
        timeout=TIMEOUT_MATRIZ,
    )
    if not isinstance(datos, dict):
        raise ErrorProveedor("OpenRouteService no devolvió una matriz válida.")
    duraciones = datos.get("durations")
    distancias = datos.get("distances")
    if not isinstance(duraciones, list) or not isinstance(distancias, list):
        raise ErrorProveedor("OpenRouteService no devolvió duraciones y distancias.")
    salida = []
    for i in range(len(orig)):
        fila = []
        for j in range(len(dest)):
            d = duraciones[i][j] if i < len(duraciones) and j < len(duraciones[i]) else None
            m = distancias[i][j] if i < len(distancias) and j < len(distancias[i]) else None
            if d is None and m is None:
                fila.append(None)
            elif d is None or m is None:
                fila.append(None)
            else:
                fila.append({
                    "duration_sec": int(round(float(d))),
                    "distance_m": int(round(float(m))),
                })
        salida.append(fila)
    return salida, len(locs)


def _matriz(origenes: list, destinos: list, forzar: bool = False) -> dict:
    if not origenes or not destinos:
        raise HTTPException(status_code=422,
                            detail="Debe enviar orígenes y destinos.")
    if len(origenes) * len(destinos) > 1000000:
        raise HTTPException(status_code=422, detail="Matriz demasiado grande.")
    clave = _hash_payload({
        "tipo": "ors_matrix_v1", "perfil": PERFIL_MATRIZ,
        "origenes": origenes, "destinos": destinos,
    })
    if not forzar:
        cacheado = _leer_cache(clave)
        if isinstance(cacheado, dict) and "matriz" in cacheado:
            return {"matriz": cacheado["matriz"], "cache": True}
    matriz = [[None for _ in destinos] for _ in origenes]
    llamadas = 0
    for i0 in range(0, len(origenes), LADO_BLOQUE_MATRIZ):
        bo = origenes[i0:i0 + LADO_BLOQUE_MATRIZ]
        for j0 in range(0, len(destinos), LADO_BLOQUE_MATRIZ):
            bd = destinos[j0:j0 + LADO_BLOQUE_MATRIZ]
            bloque, _ = _matriz_bloque(bo, bd)
            llamadas += 1
            for i, fila in enumerate(bloque):
                for j, valor in enumerate(fila):
                    matriz[i0 + i][j0 + j] = valor
    _guardar_cache(clave, "matriz", {"matriz": matriz}, TTL_MATRIZ)
    return {"matriz": matriz, "cache": False, "llamadas": llamadas}


def _error_http(error: ErrorProveedor) -> HTTPException:
    texto = str(error)
    if "HTTP 429" in texto or "HTTP 403" in texto:
        return HTTPException(
            status_code=503,
            detail="El proveedor de mapas no tiene cuota disponible en este momento. "
                   "Reintente más tarde o use la estimación local. Detalle: " + texto[:220])
    if "HTTP 401" in texto:
        return HTTPException(
            status_code=502,
            detail="El proveedor de mapas rechazó la credencial configurada.")
    return HTTPException(
        status_code=502,
        detail="No se pudo consultar el proveedor de mapas. " + texto[:220])


@router.get("/estado")
def estado(_: bool = Depends(_verificar_token)):
    return {
        "ok": True,
        "proveedor": "OpenRouteService + Photon (HeiGIT)",
        "ors_configurada": bool(_ors_key()),
        "locationiq_configurada": bool(_locationiq_key()),
        "cache_postgres": conectar_db is not None,
    }


@router.post("/geocodificar")
def geocodificar(datos: GeocodificarPeticion,
                 _: bool = Depends(_verificar_token)):
    """Devuelve candidatos de Photon para dirección + distrito."""
    try:
        resultado = _geocodificar(
            datos.direccion.strip(), datos.distrito.strip(), datos.limite)
        resultado["locationiq_configurada"] = bool(_locationiq_key())
        return {"ok": True, **resultado}
    except ErrorProveedor as e:
        raise _error_http(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail="Error interno de geocodificación: %s" % str(e)[:200])


@router.post("/geocodificar-locationiq")
def geocodificar_locationiq(datos: GeocodificarPeticion,
                            _: bool = Depends(_verificar_token)):
    """Reintenta la dirección con LocationIQ (respaldo de Photon)."""
    if not _locationiq_key():
        raise HTTPException(
            status_code=503,
            detail="LocationIQ no está configurado en el servidor.")
    try:
        return {"ok": True, **_geocodificar_locationiq(
            datos.direccion.strip(), datos.distrito.strip(), datos.limite)}
    except ErrorProveedor as e:
        raise _error_http(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail="Error interno de geocodificación LocationIQ: %s"
                   % str(e)[:200])


@router.post("/matriz")
def matriz(datos: MatrizPeticion,
           _: bool = Depends(_verificar_token)):
    """Devuelve matriz de duraciones (segundos) y distancias (metros)."""
    origenes = _validar_puntos(datos.origenes)
    destinos = _validar_puntos(datos.destinos)
    try:
        resultado = _matriz(origenes, destinos, datos.forzar)
        return {"ok": True, **resultado}
    except ErrorProveedor as e:
        raise _error_http(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail="Error interno de matriz: %s" % str(e)[:200])
