# api-flota-blackcube
Api app render

## Endpoints de despacho

La cuenta de cada teléfono usa como `username` la **placa** de la unidad. Solo
las unidades operativas con perfil de despacho habilitado pueden consultar
tiquetes. El login devuelve el objeto `vehiculo`.

| Método | Ruta | Descripción |
|---|---|---|
| GET | `/despacho/mis-tiquetes/` | Pedidos asignados a la unidad, ordenados por fecha/hora. Incluye productos, último evento y hora de llegada. |
| POST | `/despacho/evento/` | Llegada (foto obligatoria), entrega, fallo (motivo obligatorio) e incidencia. |
| POST | `/despacho/posicion/` | Posición GPS de la unidad. |

`POST /despacho/evento/` acepta `clave_cliente` para reintentos idempotentes.
Las fotos viajan en base64 y se guardan en `despacho_eventos`; el escritorio
las descarga y luego las elimina. Las posiciones se guardan en
`despacho_posiciones`.

## Proxy de mapas (OpenRouteService + Photon)

Endpoints protegidos con la cabecera `X-Mapas-Token`. El token se configura en
Render como `MAPAS_API_TOKEN` (opcional); si no se define, el servidor deriva
un token de servicio a partir de `ORS_API_KEY`. La clave de HeiGIT se configura
aparte como `ORS_API_KEY` y no se envía al escritorio.

| Método | Ruta | Descripción |
|---|---|---|
| GET | `/despacho/mapas/estado` | Comprueba que el servicio y la clave estén configurados. |
| POST | `/despacho/mapas/geocodificar` | Geocodifica con Photon (`direccion`, `distrito`, `limite`). |
| POST | `/despacho/mapas/matriz` | Matriz de duraciones y distancias con OpenRouteService. |

La matriz recibe `origenes` y `destinos` como listas de `[lat, lng]`. El
servidor las divide en bloques de hasta 3,500 combinaciones, respeta los
límites por minuto y cachea los resultados en PostgreSQL. Los tiempos de
OpenRouteService son tiempos base de la red y no incluyen tráfico en vivo.

Variables de entorno necesarias en Render:

- `ORS_API_KEY`: clave Standard de HeiGIT.
- `MAPAS_API_TOKEN` (opcional): token aleatorio largo para que solo Flota use
  el proxy. Si no se define, se deriva de `ORS_API_KEY`; en ese caso el
  escritorio guarda ese token derivado en su llavero.
