# API de compras

FastAPI y LangGraph validan solicitudes y aplican las políticas de homologación, plazo y presupuesto. La API es propietaria de los casos, aprobaciones, auditoría y órdenes simuladas. Solo consulta precios y condiciones de [cotizaciones](https://github.com/KLGomez/procurement-quotes) por HTTP. El [portal](https://github.com/KLGomez/procurement-web) se compila por separado.

## Desarrollo local con PowerShell y Python 3.12

Iniciar cotizaciones en el puerto 8001. En un entorno virtual activo ejecutar

```powershell
python -m pip install -r requirements-dev.txt
$env:PROCUREMENT_AUTH_MODE = "demo"
$env:PROCUREMENT_ORIGIN = "http://127.0.0.1:5173"
$env:QUOTES_URL = "http://127.0.0.1:8001"
python -m uvicorn app.portal:create_app --factory --host 127.0.0.1 --port 8000
```

Abrir el portal desde Vite. SQLite local usa procurement-web.db. Ejecutar `python -m unittest discover -s tests` con cotizaciones simuladas o definir LIVE_QUOTES=1 para probar el servicio real. TEST_DATABASE_URL solo admite una base PostgreSQL descartable para las pruebas de test_workflow.py.

## Alojamiento opcional

Usar el Dockerfile con Render, ruta de salud /api/health. Configurar QUOTES_URL con el origen HTTPS del catálogo y DATABASE_URL con PostgreSQL persistente de Neon y TLS. Usar PROCUREMENT_AUTH_MODE=google y PROCUREMENT_ORIGIN con el origen HTTPS exacto del portal. Registrar ese origen seguido de /api/auth/google/callback en Google. Configurar solo en el servidor GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, PROCUREMENT_SESSION_SECRET aleatoria de al menos 32 caracteres y PROCUREMENT_GOOGLE_ROLES como objeto JSON de identificadores sub a buyer o approver. Se necesitan dos cuentas distintas. No publicar el modo demo ni la API histórica app.main. El catálogo gratuito puede tardar en despertar. Si se recibe 503, esperar y volver a intentar.

El CLI y app.main se conservan para las pruebas históricas. El contenedor solo arranca app.portal. No hay pagos ni compras reales.

## Asistente de políticas con RAG (solo asesor)

La API incluye un asistente RAG en `app/rag.py` respaldado por tres documentos ficticios en `app/policies/`:

- `politica_compras.md` (alcance, criterio de selección, separación de funciones e idempotencia).
- `matriz_aprobaciones.md` (bandas de aprobación por monto en USD y registro de rechazos).
- `requisitos_proveedores.md` (homologación obligatoria, documentación, plazos y exclusiones).

Endpoints autenticados (`buyer` o `approver`):

- `GET /api/policies/documents`: lista los documentos y secciones indexadas.
- `POST /api/policies/ask`: recibe `{"question": "..."}` y devuelve la respuesta con citas exactas (`document`, `title`, `section`, `excerpt`, `score`), `grounded` y `advisory_only: true`. Si no hay respaldo documental, responde que no encontró respaldo (`grounded: false`, `citations: []`). El asistente **solo explica**; las reglas deterministas del orquestador siguen tomando todas las decisiones.

Por defecto funciona sin credenciales externas en modo extractivo local (`mode: "local_extractive"`). Para usar un LLM compatible con OpenAI Chat Completions de forma opcional, definir en el servidor `POLICY_LLM_API_URL`, `POLICY_LLM_API_KEY` y `POLICY_LLM_MODEL`. Si el proveedor no responde, vuelve de forma segura al modo extractivo citado.

Ejemplo de pruebas locales incluidas en `tests/test_rag.py`:

1. **Un documento:** «¿Quién tiene que aprobar la compra de 20 notebooks por USD 16.000?»
2. **Dos fuentes:** «Si compro 20 notebooks por USD 16.000 a un proveedor no homologado, ¿quién aprueba y puede recibir la orden?»
3. **Sin respaldo:** «¿Cuál es la política de viáticos para viajes internacionales en avión?»
