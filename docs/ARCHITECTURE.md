# Arquitectura del Orquestador de compras (v0.5.0)

> Documentación técnica didáctica de los tres repositorios activos (rama `develop`): `procurement-api`, `procurement-web` y `procurement-quotes`. Todos los proveedores, precios, órdenes y políticas son **sintéticos**; no existe integración con ERP ni pagos reales.

## 1. Mapa general (Big Picture)

El sistema resuelve el flujo completo de una solicitud de compra corporativa (equipamiento estándar: `notebooks`) combinando **automatización determinista** con **revisión humana obligatoria** y un **asistente RAG exclusivamente asesor**.

```mermaid
flowchart LR
    U["Navegador (Buyer / Approver)"] -->|"HTTPS same-origin + Cookie HttpOnly/Lax"| P["procurement-web (React 19 + Vite 7)"]
    P -->|"GET/POST /api/* (Vite dev proxy o Cloudflare Pages Functions)"| PX["Proxy same-origin (functions/api/[[path]].js)"]
    PX -->|"HTTPS /api/* (redirect: manual)"| API["procurement-api (FastAPI + LangGraph v0.5.0)"]
    PX -.->|"GET QUOTES_HEALTH_URL (waitUntil opcional, sin cookies)"| Q["procurement-quotes (FastAPI stateless v1.0.0)"]
    API -->|"GET /v1/catalog/notebooks (retry 12s -> 62s)"| Q
    API -->|"Transacciones ACID (BEGIN IMMEDIATE / FOR UPDATE)"| DB[("SQLite local / PostgreSQL Neon")]
    API -->|"Agregacion en memoria por proveedor y moneda"| DDB[("DuckDB (gasto simulado)")]
    API -->|"Lectura BM25 + bandas USD (solo asesor)"| RAG["app/rag.py + 3 politicas (.md)"]
    API -.->|"Opcional: Chat Completions (fallback extractivo)"| LLM["LLM compatible OpenAI"]
    API -.->|"OIDC PKCE S256 (modo google)"| G["Google Identity"]
```

### Por qué separar en 3 servicios

| Servicio | Responsabilidad | Qué **no** hace |
| --- | --- | --- |
| `procurement-web` | UI React 19, proxy same-origin (`/api/*`), cabeceras estáticas (`public/_headers`), formato dinámico de monedas y desambiguación visual de cuentas homónimas. | No guarda reglas de negocio, secretos ni sesiones propias. |
| `procurement-api` | Autenticación OIDC/demo, CSRF, SoD, validación estricta, grafo LangGraph, reglas deterministas, persistencia ACID, DuckDB y RAG asesor. | No confía en datos enviados desde el cliente para precios, roles ni aprobaciones. |
| `procurement-quotes` | Catálogo sintético *stateless* (`GET /health`, `GET /v1/catalog/notebooks`). | No recibe identidad del comprador, presupuesto ni decisiones; no tiene base de datos. |

## 2. Recorrido por capas en orden de ejecución

1. **Borde y proxy (`procurement-web`)**:
   - `src/main.jsx` hace todas las llamadas con `credentials: 'same-origin'` y formatea montos vía `money(cents, currency = 'USD')` (`currencyDisplay: 'code'`).
   - En local, `vite.config.js` redirige `/api` a `http://127.0.0.1:8000`.
   - En Cloudflare Pages, `functions/api/[[path]].js` exige `API_ORIGIN` con `https://`, reenvía con `{ redirect: 'manual' }` y responde `503` JSON (`Cache-Control: no-store`) ante fallos. Si existe `QUOTES_HEALTH_URL` (sin fallback hardcodeado), dispara un `fetch` en `waitUntil` solo en `GET /api/auth/session` con `{ redirect: 'error' }` y **sin reenviar cookies ni cabeceras del usuario**.
   - `public/_headers` añade `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin` y `Permissions-Policy`.
2. **Entrada HTTP y seguridad (`app/portal.py`)**:
   - `create_app()` valida configuración al iniciar: `mode="demo"` solo admite `http` en loopback (`127.0.0.1`, `::1`, `localhost`); `mode="google"` exige HTTPS (salvo loopback), `PROCUREMENT_SESSION_SECRET` de al menos 32 caracteres, `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` y un diccionario `PROCUREMENT_GOOGLE_ROLES` que mapea `sub` a `buyer` o `approver`. Desactiva `docs_url` y `redoc_url`.
   - `protect_origin` bloquea tráfico no-loopback en modo `demo`, exige `Origin == PROCUREMENT_ORIGIN` en métodos mutables (CSRF) e inyecta cabeceras de seguridad + `Cache-Control: no-store` en `/api/*`.
3. **Orquestación LangGraph (`app/portal.py` y `app/agent_flow.py`)**:
   - En `app/portal.py`, `POST /api/requests` ejecuta `build_graph()` (compilado con `@lru_cache`): grafo lineal `START -> intake -> compare_and_apply_policy -> END`. `validate_request` usa `demo_parse` + `Intake` + `RequestBody` (`extra="forbid"`, enteros estrictos).
   - `app/agent_flow.py` y `app/main.py` se conservan como implementación histórica v0.1/v0.2 sin autenticación para pruebas locales (`SqliteSaver` + `interrupt()` humano). **No** se publican en el contenedor productivo (`Dockerfile` solo arranca `app.portal:create_app --factory`).
4. **Cliente de catálogo (`app/catalog.py`)**:
   - `offers()` consulta `GET {QUOTES_URL}/v1/catalog/notebooks` y valida estrictamente con `TypeAdapter(list[Offer])`.
   - Hace un único reintento en el `GET` (`(12, 62)` segundos, `connect=5s`, `time.sleep(1)`) solo ante `502`, `503`, `504`, `TimeoutException` o `ConnectError` para absorber el *cold start* de Render. Nunca reintenta operaciones de escritura. Ante error final devuelve HTTP `503` sin guardar la solicitud.
5. **Reglas deterministas (`app/domain.py`)**:
   - `compare(data)` solo evalúa `notebook`/`notebooks` (otros ítems devuelven `[], None` sin inventar cotizaciones).
   - Excluye ofertas por `supplier_not_approved`, `delivery_deadline` (`days > max_delivery_days`) o `budget_exceeded` (`total > budget_cents`, todo en centavos enteros).
   - Elige la mejor oferta elegible minimizando la tupla `(total_cents, delivery_days, supplier)`.
6. **Persistencia transaccional y analítica (`app/store.py` + `app/analytics.py`)**:
   - `Store` detecta el motor según la URL (`postgresql://`/`postgres://` -> PostgreSQL vía `psycopg`; si no -> SQLite).
   - Tabla `procurement_case` con `id`, `payload` (JSON del expediente) y columnas indexadas `requested_by`, `created_at` y `has_order` (más migración aditiva y *backfill* automático al llamar `initialize()`).
   - `app/analytics.py:spend(orders)` deduplica por `id`, filtra `simulated is True` y agrupa `(supplier, currency)` en DuckDB en memoria.
7. **Asistente RAG de políticas (`app/rag.py` + `app/policies/*.md`)**:
   - Solo lectura y **solo asesor** (`advisory_only: true`); nunca crea ni altera expedientes.

## 3. Máquina de estados, locking e idempotencia

```mermaid
stateDiagram-v2
    [*] --> REQUESTED: "POST /requests (app.main historica)"
    REQUESTED --> AWAITING_APPROVAL: "evaluate -> hay oferta elegible"
    REQUESTED --> NO_ELIGIBLE_QUOTE: "evaluate -> sin oferta elegible"
    [*] --> AWAITING_APPROVAL: "POST /api/requests (portal v0.5.0 + LangGraph) con oferta"
    [*] --> NO_ELIGIBLE_QUOTE: "POST /api/requests (portal v0.5.0) sin oferta"
    AWAITING_APPROVAL --> APPROVED: "POST /decision (approver != requested_by, approve=true)"
    AWAITING_APPROVAL --> REJECTED: "POST /decision (approver != requested_by, approve=false)"
    APPROVED --> ORDERED: "POST /order (buyer dueno, 1ra vez)"
    ORDERED --> ORDERED: "POST /order (idempotente: devuelve misma orden)"
    REJECTED --> [*]
    NO_ELIGIBLE_QUOTE --> [*]
```

En `app/store.py`, toda transición pasa por `Store.change(rid, transition)`:
- **SQLite:** abre `BEGIN IMMEDIATE` (timeout 10s), lo que impide que dos escritores lean la misma foto antes de escribir.
- **PostgreSQL:** ejecuta `SELECT payload FROM procurement_case WHERE id=%s FOR UPDATE`, bloqueando la fila hasta `commit()` o `rollback()`.
- **Idempotencia en `POST /api/requests/{rid}/order`:** si el estado ya es `ORDERED`, devuelve exactamente `record["order"]` sin crear otro UUID ni repetir el evento `ORDERED`.

```mermaid
sequenceDiagram
    participant T1 as "Hilo 1 (POST /order)"
    participant T2 as "Hilo 2..4 (POST /order)"
    participant DB as "Store (BEGIN IMMEDIATE / FOR UPDATE)"
    T1->>DB: "transaction(write=True) -> adquiere lock exclusivo"
    T2->>DB: "transaction(write=True) -> espera lock"
    DB-->>T1: "status == APPROVED"
    T1->>DB: "genera order_id, status=ORDERED, evento ORDERED, COMMIT"
    DB-->>T2: "adquiere lock -> lee status == ORDERED"
    T2-->>T2: "if record['status'] == 'ORDERED': return record['order']"
    DB-->>T2: "COMMIT sin duplicar orden ni evento"
```

*(Nota: en `app/main.py`, `evaluate()` llama a `compare()` fuera de la transacción de escritura para no retener el lock de BD durante el HTTP al catálogo, y vuelve a validar `require_status(record, "REQUESTED")` dentro de `store.change()`.)*

## 4. Seguridad: OIDC, SoD, CSRF y cabeceras HTTP

```mermaid
sequenceDiagram
    participant U as "Navegador"
    participant CF as "Cloudflare Pages (proxy)"
    participant API as "procurement-api (protect_origin)"
    participant G as "Google OIDC"
    participant S as "Store (SQLite/PostgreSQL)"
    U->>CF: "GET /api/auth/session"
    CF-->>U: "200 + cabeceras _headers (nosniff, DENY, Referrer, Permissions)"
    U->>CF: "GET /api/auth/google"
    CF->>API: "GET /api/auth/google (redirect: manual)"
    API-->>U: "307 accounts.google.com (PKCE S256, prompt=select_account)"
    U->>G: "Autenticacion y consentimiento"
    G-->>U: "Redirect /api/auth/google/callback?code=...&state=..."
    U->>CF: "GET /api/auth/google/callback"
    CF->>API: "Valida token + email_verified=true + roles[sub]"
    alt "Rol asignado (buyer / approver)"
        API-->>U: "303 / + cookie procurement_session (SameSite=Lax, max_age=3600)"
    else "Sin rol (email verificado)"
        API-->>U: "403 JSON (google_subject) o HTML escapado (html.escape)"
    else "Error OAuth"
        API-->>U: "401 No se pudo validar la sesion"
    end
    U->>CF: "POST /api/requests/{id}/decision + Origin exacto"
    CF->>API: "protect_origin verifica Origin == PROCUREMENT_ORIGIN"
    API->>S: "transaction(write=True) + load(lock=True)"
    S-->>API: "SoD: requested_by != actor.id y estado AWAITING_APPROVAL"
    API-->>U: "200 / 403 / 409 + Cache-Control: no-store"
```

Controles adicionales clave:
- **Reevaluación de roles en cada request (`app/portal.py:identity`)**: en modo `google`, el rol se vuelve a buscar en `roles` usando `uid.removeprefix("google:")`, de modo que revocar un rol surte efecto inmediato.
- **Aislamiento entre compradores (`visible` + `Store.list_cases`/`list_orders`)**: un `buyer` solo ve y opera sus propios casos; consultar el ID de otro comprador devuelve `404` (evita enumeración).
- **Separación de funciones (SoD)**: `decision()` comprueba `record["requested_by"] == actor["id"]` y devuelve `403`, incluso si el usuario cambió de `buyer` a `approver` después de crear la solicitud.
- **Prevención XSS en 403 HTML**: `_unassigned_role_response` escapa el `sub` de Google con `html.escape()` cuando el navegador solicita `text/html`.
- **Contenedores no root**: tanto `procurement-api/Dockerfile` como `procurement-quotes/Dockerfile` corren sobre `python:3.12-slim-bookworm` con `appuser` (UID `10001`).

## 5. Asistente RAG de políticas (solo asesor)

El asistente vive en `app/rag.py` y se indexa en memoria al iniciar `PolicyAssistant` sobre los 3 documentos ficticios en `app/policies/`:

1. `politica_compras.md` (`1.1` alcance, `1.2` criterio de selección, `1.3` SoD y no autoaprobación, `1.4` emisión idempotente y carácter asesor).
2. `matriz_aprobaciones.md` (`2.1` hasta USD 5.000, `2.2` USD 5.001–25.000, `2.3` más de USD 25.000, `2.4` registro y rechazo definitivo).
3. `requisitos_proveedores.md` (`3.1` homologación obligatoria, `3.2` documentación fiscal/bancaria/integridad, `3.3` plazo SLA, `3.4` exclusiones automáticas).

> **Transparencia sobre alcance:** `matriz_aprobaciones.md` describe bandas conceptuales (Líder de Área, Gerente de Compras, CFO + Comité de Compras) para demostrar el asistente RAG. En la lógica ejecutable de `app/portal.py`, hoy existe un único rol `approver`.

```mermaid
flowchart TD
    Q["Pregunta usuario (POST /api/policies/ask, auth buyer/approver)"] --> V["PolicyQuestionBody (strip, 3..500 chars, extra=forbid)"]
    V --> T["tokenize(): NFKD sin tildes + stopwords + STEM_RULES"]
    V --> M["extract_usd_amounts(): USD 16.000 / $16000 / 16.000 dolares"]
    T --> G1{"Hay terminos distintivos en vocabulario y cobertura >= 60% (o banda USD)?"}
    M --> G1
    G1 -->|"No (ej. viaticos en avion / criptomonedas)"| NS["grounded: false, citations: [], NO_SUPPORT_MESSAGE"]
    G1 -->|"Si"| BM["Score BM25 (k1=1.4, b=0.75) + peso doble en encabezado"]
    BM --> BH["Bonus banda USD (+4.5 si pide aprob/matriz/quien, +1.5 otros)"]
    BH --> TH{"Score >= min_score (1.6)?"}
    TH -->|"No"| NS
    TH -->|"Si"| GR["Seleccion greedy (top_k=3): prioriza mejor chunk + nuevos terminos + bonus otro doc (+0.8)"]
    GR --> LM{"generator inyectado o env POLICY_LLM_* completo?"}
    LM -->|"Si"| LLM["Chat Completions (temperature=0, solo contexto citado)"]
    LLM -->|"Error HTTP/JSON"| EX["Fallback seguro: _build_extractive_answer()"]
    LM -->|"No (default)"| EX
    LLM -->|"OK"| OUT["PolicyAnswer (grounded=true, advisory_only=true, mode='llm')"]
    EX --> OUT2["PolicyAnswer (grounded=true, advisory_only=true, mode='local_extractive')"]
```

### Detalles de implementación y las 3 pruebas clave (`tests/test_rag.py`)

- **Indexado por sección (`##`)**: repetir `section` dos veces (`f"{title} {section} {section} {body}"`) refuerza el peso de títulos clave en BM25. `_detect_amount_band` extrae `(min_usd, max_usd)` de los encabezados/cuerpos (`de/entre`, `hasta`, `más de`).
- **Compuerta de grounding**: si no hay términos distintivos en el vocabulario o la cobertura es `< 0.6` (salvo coincidencia de banda USD), devuelve `grounded=False`, `citations=[]` y `NO_SUPPORT_MESSAGE` **sin invocar al LLM**.
- **Selección greedy multi-documento**: tras elegir el chunk mejor puntuado, suma otros chunks (hasta `top_k=3`) que aporten términos distintivos no cubiertos, con un bonus de `+0.8` si provienen de un documento distinto y un piso de `max(min_score, first_score * 0.35)`.
- **3 escenarios clave verificados**:
  1. **Un documento (`test_single_document_question_cites_exact_section`):** «¿Quién tiene que aprobar la compra de 20 notebooks por USD 16.000?» -> cita primaria `matriz_aprobaciones.md` / `2.2 Compras medianas (de USD 5.001 a USD 25.000)` (`Gerente de Compras`).
  2. **Dos fuentes (`test_multi_document_question_combines_two_sources`):** «Si compro 20 notebooks por USD 16.000 a un proveedor no homologado, ¿quién aprueba y puede recibir la orden?» -> combina `matriz_aprobaciones.md` (`2.2`) y `requisitos_proveedores.md` (`3.1` o `3.4`).
  3. **Sin respaldo (`test_unsupported_questions_return_no_support`):** preguntas sobre viáticos en avión o criptomonedas -> `grounded: false`, `citations: []`, `NO_SUPPORT_MESSAGE`.

Además, `test_endpoints_require_auth_and_never_mutate_cases` verifica `401` sin sesión, `403` ante `Origin` inválido y que consultar políticas no crea expedientes; y `test_generator_only_called_when_grounded` confirma que el generador LLM solo se llama cuando hay citas.

## 6. Conceptos clave y trampas comunes

1. **Locking pesimista + idempotencia (`app/store.py`):** usar `BEGIN IMMEDIATE` (SQLite) y `FOR UPDATE` (PostgreSQL) evita que peticiones concurrentes lean `APPROVED` simultáneamente. *Trampa si se hiciera mal:* 4 reintentos de `POST /order` generarían 4 órdenes distintas y multiplicarían el gasto en DuckDB.
2. **Separación de funciones (SoD) ligada a `requested_by`, no solo al rol:** *Trampa si se hiciera mal:* un usuario que pasa de `buyer` a `approver` podría aprobar su propia solicitud (`test_no_self_approval_even_after_role_change`).
3. **Proxy same-origin con `redirect: 'manual'` y `QUOTES_HEALTH_URL` sin credenciales:** *Trampa si se hiciera mal:* cookies `SameSite=Lax` rotas entre dominios, fuga de cookies hacia el catálogo externo o respuestas HTML del proxy en vez de `503` JSON.
4. **Reintentos únicamente en lecturas (`GET`) y fuera de transacciones de escritura:** *Trampa si se hiciera mal:* duplicar `POST` al reintentar o retener bloqueos de BD durante 62 segundos de *cold start*.
5. **Grounding previo a la generación LLM (`app/rag.py`):** *Trampa si se hiciera mal:* alucinaciones creíbles sin respaldo documental o caída total del endpoint si el proveedor LLM externo falla (aquí se cae de forma segura a `local_extractive`).

## 7. CI y verificación

`.github/workflows/ci.yml` ejecuta (en `push` a `main` y `pull_request`):
1. Pruebas de API con SQLite (`python -m unittest discover -s tests -v`).
2. Pruebas de persistencia y portal contra un servicio **PostgreSQL 16** real (`test_workflow.py` y `test_portal.py` con `TEST_DATABASE_URL`).
3. Construcción de la imagen Docker (`docker build -t procurement-api:ci .`).

> Observación de rama: si se desea ejecutar CI automáticamente en cada push a `develop`, conviene añadir `develop` a `on.push.branches` en `.github/workflows/ci.yml`.
