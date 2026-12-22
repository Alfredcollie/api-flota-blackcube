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
