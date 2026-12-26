# api-flota-blackcube
Api app render

## Endpoints de despacho

La cuenta de cada teléfono usa como `username` la **placa** de la unidad. Solo
las unidades operativas con perfil de despacho habilitado pueden consultar
tiquetes. El login devuelve el objeto `vehiculo`.

| Método | Ruta | Descripción |
|---|---|---|
| GET | `/despacho/mis-tiquetes/` | Pedidos de **hoy (hora de Perú)** asignados a la unidad y con **bultos > 0**, ordenados por fecha/hora. Incluye productos, último evento, hora de llegada y solo las rutas activas de hoy. |
| POST | `/despacho/evento/` | Llegada (foto obligatoria), entrega, fallo (motivo obligatorio) e incidencia. |
| POST | `/despacho/posicion/` | Posición GPS de la unidad. |

`POST /despacho/evento/` acepta `clave_cliente` para reintentos idempotentes.
Las fotos viajan en base64 y se guardan en `despacho_eventos`; el escritorio
las descarga y luego las elimina. Las posiciones se guardan en
`despacho_posiciones`.

## Proxy de mapas (OpenRouteService + Photon, con LocationIQ alternativo)

Endpoints protegidos con la cabecera `X-Mapas-Token`. El token se configura en
Render como `MAPAS_API_TOKEN` (opcional); si no se define, el servidor deriva
un token de servicio a partir de `ORS_API_KEY`. La clave de HeiGIT se configura
aparte como `ORS_API_KEY` y no se envía al escritorio.

| Método | Ruta | Descripción |
|---|---|---|
| GET | `/despacho/mapas/estado` | Comprueba que el servicio y la clave estén configurados. |
| POST | `/despacho/mapas/geocodificar` | Geocodifica con Photon (`direccion`, `distrito`, `limite`). |
| POST | `/despacho/mapas/geocodificar-locationiq` | Reintento alternativo con LocationIQ. |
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
- `LOCATIONIQ_API_KEY` (opcional): access token de LocationIQ. Si está
  definido, Flota lo usa como geocodificador alternativo cuando Photon no
  valida la dirección. La respuesta de `/geocodificar` incluye
  `locationiq_configurada: true` para que el escritorio haga el reintento.
- `LOCATIONIQ_URL` (opcional): URL del endpoint de búsqueda; por defecto
  `https://us1.locationiq.com/v1/search`.

El plan gratuito de LocationIQ permite 5,000 solicitudes por día, 2 por
segundo y 60 por minuto. Su caché se guarda por un máximo de 48 horas y el
escritorio muestra la atribución "Search by LocationIQ.com" que exige el uso
comercial gratuito.
