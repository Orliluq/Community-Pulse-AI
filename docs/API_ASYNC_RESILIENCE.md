# Resiliencia de API — Flujo Asíncrono con `job_id`, Estado y Polling

Este documento especifica el diseño y el contrato del flujo asíncrono para superar el límite síncrono de **29 segundos** de Amazon API Gateway REST API durante arranques en frío de SageMaker Serverless o lotes grandes (50 comentarios + LLM generativo), **sin romper el contrato actual `POST /analyze` del frontend**.

---

## 1. Problema actual y objetivo

- API Gateway REST API corta las integraciones síncronas a los 29 s (`504 Gateway Timeout`).
- Actualmente `backend/lambda/handler.py` aplica un presupuesto de 27 s (`RESPONSE_BUDGET_SECONDS = 27.0`) y degrada a `analysis_status: "partial"` si quedan menos de 3 s para el LLM.
- Objetivo: permitir que solicitudes largas se ejecuten en segundo plano (hasta el timeout de Lambda, p. ej. 60 s, presupuesto de worker de 55 s) mediante un identificador de trabajo (`job_id`), consulta de estado (`GET /analyze/jobs/{job_id}`) y polling transparente en el cliente, manteniendo `POST /analyze` 100% retrocompatible.

---

## 2. Arquitectura propuesta

```text
Frontend (React)
   │
   ├─► POST /analyze           (síncrono por defecto → HTTP 200 AnalysisResponse)
   │
   ├─► POST /analyze/jobs      (o POST /analyze?async=true)
   │        │
   │        ▼
   │   API Gateway ──► Lambda (API handler)
   │                     ├─ 1. Valida comments (mismas reglas 1..50, <=2000 chars)
   │                     ├─ 2. Crea job_id (UUID v4) en DynamoDB (status="queued", ttl=+24h)
   │                     ├─ 3. Invoca Lambda async (InvocationType="Event", payload interno)
   │                     └─ 4. Devuelve HTTP 202 Accepted {job_id, status, poll_after_ms, status_url}
   │                                         │
   │                                         ▼ (en segundo plano, presupuesto 55 s)
   │                                   Lambda (worker)
   │                                     ├─ Marca status="processing"
   │                                     ├─ Clasifica con SageMaker + Insights LLM
   │                                     └─ Guarda status="completed" + result (o "failed" + error)
   │
   └─► GET /analyze/jobs/{job_id} (polling con backoff acotado)
            │
            ▼
       API Gateway ──► Lambda (API handler) ──► DynamoDB GetItem
                         └─ HTTP 200 {job_id, status, result? | error?, poll_after_ms?}
```

---

## 3. Contrato HTTP (retrocompatible)

### 3.1. `POST /analyze` (contrato existente — sin cambios por defecto)

- Solicitud: `{"comments": ["..."]}`.
- Respuesta por defecto: **HTTP 200 OK** con el objeto `AnalysisResponse` actual.
- Opt-in asíncrono: `POST /analyze?async=true` o `{"comments": [...], "async": true}` delega en el mismo flujo que `POST /analyze/jobs` y devuelve **HTTP 202 Accepted**.

### 3.2. `POST /analyze/jobs` (creación de trabajo asíncrono)

- Solicitud: `{"comments": ["..."]}` (validación idéntica a `POST /analyze`).
- Respuesta **HTTP 202 Accepted**:

```json
{
  "job_id": "550e8400-e29b-41d4-a716-446655440000",
  "status": "queued",
  "created_at": "2026-12-28T20:35:00Z",
  "poll_after_ms": 1500,
  "status_url": "/analyze/jobs/550e8400-e29b-41d4-a716-446655440000"
}
```

- Si el almacenamiento de trabajos (`JOBS_TABLE_NAME`) no está configurado todavía en AWS, responde **HTTP 501 Not Implemented** con un mensaje claro (sin afectar `POST /analyze`).

### 3.3. `GET /analyze/jobs/{job_id}` (consulta de estado)

- `job_id` debe ser un UUID v4 válido; de lo contrario devuelve **HTTP 400 Bad Request**.
- Si no existe o expiró por TTL, devuelve **HTTP 404 Not Found**.
- Estados posibles (**HTTP 200 OK**):
  - `queued` / `processing`: incluye `job_id`, `status`, `created_at`, `updated_at`, `poll_after_ms`.
  - `completed`: incluye `result` con el objeto exacto `AnalysisResponse` (`complete` o `partial`), validable con `assertAnalysisShape`.
  - `failed`: incluye `error` (mensaje sanitizado, sin trazas internas ni ARNs).

---

## 4. Almacenamiento de trabajos (DynamoDB)

- Tabla propuesta (opt-in en CDK futuro): `community-pulse-analysis-jobs`.
- Clave de partición: `job_id` (`S`).
- Facturación: `PAY_PER_REQUEST` (costo cero sin tráfico).
- Expiración automática (TTL): atributo `ttl` (epoch Unix = creación + 24 horas) para no retener comentarios de usuarios indefinidamente.
- Almacenamiento del resultado: campo `result_json` (JSON serializado) para evitar conflictos de tipo `float` vs `Decimal` en DynamoDB.

---

## 5. Estrategia de polling en el frontend

`frontend/src/utils/sentimentEngine.ts` mantiene intacta la firma `processCommentsPipeline(comments, customApiUrl): Promise<AnalysisResponse>`:

- Si la API responde **HTTP 200**, devuelve `assertAnalysisShape(body)` directamente (comportamiento actual).
- Si la API responde **HTTP 202**, lee `job_id`, `status_url` y `poll_after_ms` y realiza polling sobre `GET <apiUrl>/analyze/jobs/<job_id>`:
  - Backoff acotado: inicia en `poll_after_ms` (por defecto `1500 ms`), escala gradualmente hasta `5000 ms`.
  - Presupuesto máximo de espera configurable (por defecto `90 s`), con cancelación limpia y error explícito en caso de timeout o `status: "failed"`.
  - Reintento acotado ante errores transitorios `429` / `502` / `503` / `504` durante el polling.

---

## 6. Despliegue gradual (sin romper producción ni CDK)

Este PR implementa el código backend/frontend y sus pruebas unitarias **sin modificar `infrastructure/stacks/community_pulse_stack.py`**. Cuando el stack CDK esté reconciliado (Paso 3), habilitar el modo asíncrono en AWS requiere únicamente:

1. Añadir tabla DynamoDB `community-pulse-analysis-jobs` con TTL `ttl` y `PAY_PER_REQUEST`.
2. Conceder a `CommunityPulseLambdaRole` los permisos mínimos:
   - `dynamodb:PutItem`, `dynamodb:GetItem`, `dynamodb:UpdateItem` sobre el ARN de la tabla.
   - `lambda:InvokeFunction` sobre el ARN de `community-pulse-analyzer` (solo invocación asíncrona `Event`).
3. Exponer `JOBS_TABLE_NAME` en las variables de entorno de Lambda.
4. Añadir en API Gateway las rutas `POST /analyze/jobs` y `GET /analyze/jobs/{job_id}` (y `GET` en CORS).
