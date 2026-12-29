# API de compras

Servicio **FastAPI y LangGraph (v0.6.0-alpha.1)** que valida solicitudes de compra, aplica reglas deterministas de homologación, plazo y presupuesto, gestiona aprobaciones con separación de funciones (SoD), emite órdenes simuladas idempotentes y ofrece un asistente RAG **solo asesor** sobre políticas ficticias.

- **Documentación de arquitectura y diagramas:** [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- **Catálogo sintético:** [procurement-quotes](https://github.com/KLGomez/procurement-quotes)
- **Portal web:** [procurement-web](https://github.com/KLGomez/procurement-web)

> Todos los precios, proveedores, órdenes y políticas son sintéticos. No hay pagos ni compras reales. El contenedor solo ejecuta `app.portal:create_app --factory` (la API histórica `app.main` y `app.agent_flow` se conservan únicamente para pruebas locales).

## Arranque local en Windows PowerShell (Python 3.12)

Iniciá primero `procurement-quotes` en el puerto `8001`. Luego, desde un entorno virtual activo en `procurement-api`:

```powershell
python -m pip install -r requirements-dev.txt
$env:PROCUREMENT_AUTH_MODE = "demo"
$env:PROCUREMENT_ORIGIN = "http://127.0.0.1:5173"
$env:QUOTES_URL = "http://127.0.0.1:8001"
python -m uvicorn app.portal:create_app --factory --host 127.0.0.1 --port 8000
```

Por defecto SQLite local usa `procurement-web.db`. Para probar con el portal, ejecutá Vite en `procurement-web` (`http://127.0.0.1:5173`).

## Endpoints principales (`app.portal`)

### Autenticación y salud
- `GET /api/health`: estado del servicio (`{"status": "ok", "simulation": true}`).
- `GET /api/auth/session`: usuario actual y modo (`demo` o `google`).
- `POST /api/auth/demo`: inicia sesión con `buyer` o `approver` (solo en modo `demo` y loopback).
- `GET /api/auth/google` y `GET /api/auth/google/callback`: flujo OIDC con PKCE S256 y `prompt="select_account"`.
- `POST /api/auth/logout`: limpia la sesión.

### Negocio y analítica (autenticados)
- `GET /api/dashboard`: expedientes visibles (`limit=100`) y gasto agregado DuckDB.
- `GET /api/requests` y `GET /api/requests/{rid}`: listado y detalle (un `buyer` solo ve sus solicitudes; otros IDs responden `404`).
- `POST /api/requests` *(solo `buyer`)*: valida con LangGraph (`intake -> compare_and_apply_policy`), consulta `QUOTES_URL` y guarda en `AWAITING_APPROVAL` o `NO_ELIGIBLE_QUOTE`.
- `POST /api/requests/{rid}/decision` *(solo `approver` distinto de `requested_by`)*: aprueba o rechaza con motivo escrito (`APPROVED` / `REJECTED`).
- `POST /api/requests/{rid}/order` *(solo `buyer` dueño)*: emite orden simulada idempotente desde `APPROVED` a `ORDERED`.
- `GET /api/spend`: gasto simulado agrupado por `(supplier, currency)` en DuckDB.

### Asistente RAG de políticas (solo asesor)
Respaldado por tres documentos ficticios en `app/policies/`: `politica_compras.md`, `matriz_aprobaciones.md` y `requisitos_proveedores.md`.

- `GET /api/policies/documents`: lista documentos y secciones indexadas (`advisory_only: true`).
- `POST /api/policies/ask`: recibe `{"question": "..."}` (3–500 caracteres) y devuelve `answer`, `grounded`, `advisory_only: true`, `mode` (`"local_extractive"` o `"llm"`) y `citations` exactas (`document`, `title`, `section`, `excerpt`, `score`). Sin respaldo documental responde `grounded: false` y `citations: []`. Nunca modifica expedientes.

## Variables de entorno

| Variable | Uso | Obligatoria |
| --- | --- | --- |
| `PROCUREMENT_AUTH_MODE` | `google` (por defecto) o `demo` (solo loopback HTTP). | Sí en prod |
| `PROCUREMENT_ORIGIN` | Origen exacto del portal (HTTPS en modo `google`, loopback HTTP en `demo`). | Sí |
| `QUOTES_URL` | Origen del catálogo `procurement-quotes` (default local `http://127.0.0.1:8001`). | Sí en prod |
| `DATABASE_URL` | URL PostgreSQL (`postgresql://...`, ej. Neon con TLS) o ruta SQLite (default `procurement-web.db`). | Sí en prod |
| `PROCUREMENT_SESSION_SECRET` | Clave aleatoria de >= 32 caracteres para firmar la cookie `procurement_session`. | Sí en `google` |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Credenciales OAuth de Google (callback `{PROCUREMENT_ORIGIN}/api/auth/google/callback`). | Sí en `google` |
| `PROCUREMENT_GOOGLE_ROLES` | Objeto JSON que mapea `sub` de Google a `"buyer"` o `"approver"` (dos cuentas distintas). | Sí en `google` |
| `POLICY_LLM_API_URL` | Endpoint opcional compatible con OpenAI Chat Completions para redactar respuestas RAG. | No |
| `POLICY_LLM_API_KEY` | API key opcional del proveedor LLM (solo servidor). | No |
| `POLICY_LLM_MODEL` | Identificador del modelo LLM opcional. | No |

> Si las tres variables `POLICY_LLM_*` están definidas, el RAG usa el LLM con `temperature=0` únicamente cuando hay citas; ante cualquier error HTTP o de formato vuelve de forma segura al modo `local_extractive`.

## Pruebas (SQLite, PostgreSQL y catálogo real)

```powershell
# Suite completa con SQLite y catálogo simulado
python -m unittest discover -s tests -v

# Pruebas de persistencia y portal contra una base PostgreSQL descartable
$env:TEST_DATABASE_URL = "postgresql://usuario:clave@localhost:5432/procurement_test"
python -m unittest discover -s tests -p test_workflow.py -v
python -m unittest discover -s tests -p test_portal.py -v

# Pruebas contra el servicio procurement-quotes real (por ejemplo en http://127.0.0.1:8001)
$env:LIVE_QUOTES = "1"
$env:QUOTES_URL = "http://127.0.0.1:8001"
python -m unittest discover -s tests -v
```

*(Limpiá `TEST_DATABASE_URL` y `LIVE_QUOTES` con `Remove-Item Env:TEST_DATABASE_URL` / `Remove-Item Env:LIVE_QUOTES` si querés volver al modo simulado por defecto. `TEST_DATABASE_URL` limpia datos en `test_portal.py`: usar solo una base descartable.)*

## Despliegue opcional

Usar el `Dockerfile` (imagen `python:3.12-slim-bookworm`, usuario no root `appuser` UID `10001`, puerto `${PORT:-8000}`) en Render u otro PaaS Docker con ruta de salud `/api/health`. Configurar `DATABASE_URL` (PostgreSQL con TLS, ej. Neon), `QUOTES_URL` (HTTPS), `PROCUREMENT_AUTH_MODE=google`, `PROCUREMENT_ORIGIN` (HTTPS exacto del portal), credenciales Google y `PROCUREMENT_GOOGLE_ROLES` solo en el servidor. No publicar el modo `demo` ni `app.main`. Si el catálogo gratuito está despertando y responde `503`, esperar y reintentar.

## Licencia

Este proyecto se distribuye bajo la licencia [MIT](LICENSE).

## Operación de la alpha 1

Publicar primero la API y luego el portal. Mantener el catálogo v1 y los planes gratuitos. No hay tareas periódicas de activación.

En POST /api/requests, Idempotency-Key acepta un UUID opcional. Cada comprador tiene su propio espacio de claves. Una creación devuelve 201, una repetición devuelve 200 con el expediente actual y un cambio de datos con la misma clave devuelve 409. Sin cabecera cada envío crea un expediente independiente. El índice único protege la escritura concurrente aunque dos peticiones simultáneas puedan consultar el catálogo.

Al iniciar se agregan creation_key e input_hash opcionales y un índice único por comprador y clave. Las filas anteriores mantienen ambos campos nulos. Para volver atrás, retirar primero el portal nuevo y conservar las columnas. La versión anterior ignora las claves.

Server-Timing informa la duración en la API en ms. El registro de cotizaciones incluye duration_ms y attempts (incluye espera y reintento). Comparar con el tiempo observado en el navegador para distinguir el arranque de la atención de la petición. El tablero usa una conexión y una instantánea para expedientes y gasto. El asistente se inicializa al consultarlo.
