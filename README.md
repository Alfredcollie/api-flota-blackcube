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

## Asistencia GPS con reconocimiento facial (app Android)

La app Android *Asistencia Black Riders* registra llegada y salida de los choferes
de Flota. Las ubicaciones permitidas se administran en **Configuración General de
Flota → Geocercas de la App «Asistencia GPS»** (tabla `configuracion_geocerca`,
columna `radio` en metros; 30 m por defecto). Las fotos «Foto Carnet» se copian
desde **Control de Choferes** a la tabla privada `asistencia_biometria` con el
botón «Sincronizar fotos».

El reconocimiento facial se ejecuta **en el teléfono** (TensorFlow Lite
MobileFaceNet + ML Kit, con prueba de vida por parpadeo). La API solo recibe la
selfie de evidencia y la similitud calculada. Cada marcación guarda en
`asistencia_marcaciones` la fecha/hora del servidor (zona `America/Lima`),
coordenadas, precisión GPS, ubicación y selfie.

Reglas:

- La **primera** marca del día es la **llegada** y la **última** es la **salida**.
- Si hay una sola marca en el día, queda como llegada y no hay salida.
- Solo se acepta si el GPS cae dentro del radio de una ubicación activa (la API
  vuelve a validar la distancia; no confía solo en la app).
- `clave_cliente` hace idempotente el reintento de una misma marcación.
- Umbral de similitud coseno: `ASISTENCIA_UMBRAL_FACIAL` (**0.42** por defecto).
  La app construye las plantillas de cada chofer con su Foto Carnet y hasta 2
  selfies recientes verificadas (similitud >= 0.50). En Android 10 o superior
  no es posible leer el IMEI; el vínculo del celular usa el código estable del
  dispositivo (Android ID) y se registra automáticamente en el primer uso.
- **Placa de la unidad:** después de registrar la llegada, la app pide elegir
  una sola vez al día la placa de la unidad que maneja. Solo se listan las
  unidades con `flota_vehiculos.estado = 'Operativo'`; si el chofer tiene
  móvil asignado en Control de Choferes, esa placa aparece sugerida y puede
  cambiarla. Mientras no la elija, la jornada queda como **pendiente de placa**
  (`placa_pendiente: true`) y el reporte de Flota lo muestra así. La placa
  elegida se aplica a todas las marcas del día y las marcas siguientes
  (por ejemplo la salida) la heredan; no se puede cambiar desde la app.
  `POST /asistencia/marcar/` también acepta `placa` si se desea enviarla en la
  propia marca (debe ser una unidad operativa). `POST /asistencia/placa/`
  elige la placa de un día ya iniciado: si ya hay otra placa distinta ese día
  responde `409`.
- **Actividad de la jornada:** después de elegir la placa, la app pide
  obligatoriamente elegir **Despacho** o **Producción** en un desplegable.
  Queda para todas las marcas de ese día y las marcas siguientes la heredan.
  Si alguna vez queda pendiente, el reporte la muestra como pendiente y la
  app no permite registrar la siguiente marca hasta elegirla. Se guarda una
  sola vez al día; si ese día ya hay otra actividad distinta, `POST
  /asistencia/actividad/` responde `409`. `POST /asistencia/marcar/` también
  acepta `actividad` de forma opcional.
- **Celular vinculado:** `flota_vehiculos.celular_modo` indica si la unidad usa
  `Unidad` (celular fijo) o `Chofer` (celular personal del chofer). Al primer
  ingreso con rostro verificado, el dispositivo queda vinculado a la unidad o
  al chofer según ese modo. Un celular distinto recibe `403` hasta que el
  administrador libere el vínculo en Flota. Si la unidad no tiene placa
  asignada, el vínculo queda por chofer y la placa se elige como antes.
  Al validar el celular, si el chofer tiene una unidad operativa asignada, esa
  placa se aplica automáticamente a las marcas de hoy que estén sin placa.
- **Chofer descansero:** la bandera `choferes.es_descansero` se marca en el
  módulo Control de Choferes de Flota. Para esos choferes la API **no aplica
  automáticamente** la placa de su móvil asignado (ni en `POST
  /asistencia/dispositivo/` ni en sus marcas). Después de registrar la llegada,
  la app muestra un desplegable con las unidades operativas que aún **no han
  sido tomadas en la jornada del día**: una unidad cuenta como tomada si tiene
  cualquier marca de ese día con su placa, aunque el chofer ya haya marcado
  salida. `POST /asistencia/placa/` responde `409` si un descansero intenta
  tomar una unidad usada hoy por otro chofer. Los choferes que no son
  descanseros conservan el comportamiento anterior.
- **Foto del tablero:** después de cada marca, la app pide una foto del
  tablero como evidencia del kilometraje (sin OCR). La foto se guarda en la
  marca (`foto_tablero_base64`) y el resumen expone `tiene_tablero` por marca y
  `tablero_pendiente` por día. La app no permite otra marca mientras haya fotos
  pendientes del día. Las marcas anteriores a la activación tienen
  `tablero_obligatorio=false` y no bloquean el flujo.
- **Marcas manuales por contingencia (Flota):** el módulo Asistencia GPS de
  Flota tiene un botón (solo Administrador / Super Administrador) para
  registrar una llegada o salida de cualquier chofer sin usar la app. Esas
  marcas guardan `latitud` y `longitud` nulas (sin GPS), no tienen verificación
  facial y quedan con `tablero_obligatorio=false`, así que no bloquean a la
  app. La placa, la actividad, el lugar, la selfie y la foto del tablero son
  opcionales. `/asistencia/hoy/` e `/asistencia/historial/` las incluyen
  normalmente; sigue valiendo la regla primera marca = llegada y última marca =
  salida (si hay dos o más). Por eso `asistencia_marcaciones.latitud` y
  `longitud` aceptan `NULL`.

| Método | Ruta | Descripción |
|---|---|---|
| GET | `/asistencia/estado/` | Comprobación del servicio y conteos. |
| GET | `/asistencia/choferes/` | Choferes activos (con `placa_asignada` sugerida y `descansero`), si tienen Foto Carnet, geocercas activas, `vehiculos` operativos y umbral. |
| GET | `/asistencia/unidades-libres/?dni=...&fecha=AAAA-MM-DD` | Unidades operativas que aún no tienen ninguna marca en la jornada del día. Las usa el desplegable del chofer descansero. |
| GET | `/asistencia/referencias/` | Fotos carnet y `selfies_extra` de los choferes activos (plantillas para la comparación en el teléfono). |
| POST | `/asistencia/marcar/` | Registra una marca con GPS + selfie + similitud verificada. |
| POST | `/asistencia/placa/` | Elige la placa de la jornada (`dni`, `placa`, `fecha` opcional AAAA-MM-DD). Para choferes descanseros exige que la unidad esté libre ese día. Devuelve `resumen_dia`. |
| POST | `/asistencia/actividad/` | Elige la actividad de la jornada (`dni`, `actividad`: `Despacho` o `Producción`, `fecha` opcional). Devuelve `resumen_dia`. |
| POST | `/asistencia/dispositivo/` | Valida o vincula el celular (`dni`, `device_id`). Devuelve `placa` (vacía para descanseros), `celular_modo`, `descansero` y datos del vínculo. |
| POST | `/asistencia/tablero/` | Guarda la foto del tablero de una marca (`id`, `dni`, `foto_base64`). Devuelve `resumen_dia`. |
| GET | `/asistencia/historial/?dni=...&dias=30` | Resumen diario y detalle de marcas del chofer. |
| GET | `/asistencia/hoy/?dni=...` | Resumen del día actual (hora de Perú). |

Tablas creadas automáticamente por la API: `asistencia_biometria`,
`asistencia_marcaciones` (con las columnas `placa`, `actividad`,
`foto_tablero_base64` y `foto_tablero_en`); columnas nuevas en
`configuracion_geocerca` (`nombre`, `actualizado_en`), y en
`flota_vehiculos`/`choferes` para el vínculo del celular
(`celular_modo`, `dispositivo_app_id`, `dispositivo_registrado_en`); además
`choferes.es_descansero` para los choferes descanseros. El módulo
**Asistencia GPS (App)** del escritorio consulta estas tablas, muestra la placa
y la actividad o «Pendiente», permite ver el detalle con selfies y la foto del
tablero, y exporta a Excel.

## Auditoría de intentos de inicio de sesión

Cada rechazo del login de escritorio queda en la base del programa:

- Flota: `flota_login_intentos`
- Eventos: `eventos_login_intentos`

Columnas: `fecha` (UTC), `usuario`, `motivo`, `ip_aproximada`, `agente`.
Motivos: `usuario_inexistente`, `contrasena_incorrecta`,
`usuario_desactivado` y `bloqueado_por_intentos` (cuando la API responde 429
por superar el límite de intentos). **Nunca** se guarda la contraseña ni el
token.
La IP se almacena ofuscada (por ejemplo `181.65.x.x`); `agente` es el
User-Agent del cliente.

Las tablas se crean automáticamente al primer intento fallido, con RLS y sin
permisos para `anon`, `authenticated` ni el rol de las sesiones temporales.
Para revisar los últimos intentos:

```sql
SELECT fecha, usuario, motivo, ip_aproximada, agente
FROM flota_login_intentos
ORDER BY fecha DESC
LIMIT 50;
```

En Eventos, cambia el nombre por `eventos_login_intentos`.
