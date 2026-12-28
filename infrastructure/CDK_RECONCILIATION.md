# Reconciliación de CDK y `cdk diff` reproducible

Este documento define el procedimiento de solo lectura para reconciliar el estado real desplegado en AWS con la pila CDK (`CommunityPulseStack`) **antes de ejecutar cualquier `cdk deploy`**.

---

## 1. Por qué `cdk diff` por sí solo no es suficiente

Durante la validación del 21 de noviembre de 2026 (ver `README.md`, sección 11.7), la configuración del endpoint de SageMaker y el paquete de Lambda se actualizaron manualmente mediante AWS CLI.

- **`cdk diff`** compara únicamente la plantilla sintetizada localmente contra la última plantilla almacenada en CloudFormation (`GetTemplate`). No detecta cambios realizados fuera de banda en consola o AWS CLI.
- **`scripts/reconcile_cdk.py`** combina tres comprobaciones de solo lectura sin modificar recursos:
  1. **Auditoría estática de CDK** (funciona sin credenciales AWS con `--offline`).
  2. **Plantilla y drift de CloudFormation** (`GetTemplate` + `DetectStackDrift` + `DescribeStackResourceDrifts`).
  3. **Inspección directa en tiempo de ejecución** de SageMaker (`community-pulse-sentiment`, `community-pulse-insights-llm`), Lambda (`community-pulse-analyzer`) y API Gateway (`community-pulse-api/prod`).

Toda la salida y los informes generados redactan automáticamente ARNs, IDs de cuenta de 12 dígitos, URLs y hostnames de API Gateway.

---

## 2. Hallazgos verificados en auditoría offline (sin credenciales AWS)

Resultados verificados sintetizando `infrastructure/app.py` sobre `main`:

| Hallazgo | Severidad | Recurso CDK | Impacto en un futuro `cdk deploy` |
|---|---|---|---|
| `ModelName="community-pulse-sentiment-model"` fijo | **Alta** | `SentimentModel` (`AWS::SageMaker::Model`) | Cualquier cambio en imagen, `HF_MODEL_ID` o entorno exige reemplazo y **falla en CloudFormation** por colisión de nombre físico (a diferencia de `InsightsLlmModel`, que ya usa nombre generado). |
| `EndpointConfigName="community-pulse-sentiment-config"` fijo | **Alta** | `SentimentEndpointConfig` (`AWS::SageMaker::EndpointConfig`) | Cualquier cambio en memoria/concurrencia serverless o modelo exige reemplazo y **falla en CloudFormation**. Especialmente sensible por los cambios manuales del 21 nov. |
| `LLM_PROVIDER` por defecto es `sagemaker` | **Alta (operativa)** | `InsightsLlm*` + `AnalyzerFunction` | Ejecutar `cdk diff`/`cdk deploy` sin fijar `LLM_PROVIDER=bedrock` intentará crear **3 recursos nuevos** (`InsightsLlmModel`, `InsightsLlmEndpointConfig`, `InsightsLlmEndpoint` en GPU `ml.g5.xlarge`, facturado por hora) y cambiará las variables de entorno de Lambda. |
| `AWS_REGION = "us-east-2"` fijo en URIs ECR | **Media** | `HF_INFERENCE_IMAGE_URI`, `LLM_TGI_IMAGE_URI` | Si se sintetiza para otra región distinta de `us-east-2`, la imagen ECR sigue apuntando a `us-east-2`. |

### Diferencia sintetizada entre proveedores

- `LLM_PROVIDER=bedrock`: **21 recursos**, 6 outputs (alineado con el despliegue base sin endpoint GPU).
- `LLM_PROVIDER=sagemaker`: **24 recursos**, 7 outputs (+3 recursos del endpoint GPU `community-pulse-insights-llm`, modificación de `Environment` en `AnalyzerFunction`, +output `LlmEndpointName`).

---

## 3. Flujo reproducible de reconciliación y `cdk diff`

### Paso A — Auditoría offline (sin credenciales AWS)

```bash
python scripts/reconcile_cdk.py --offline
```

### Paso B — Reconciliación en vivo (solo lectura, contra la línea base desplegada)

Ejecutar desde una máquina con credenciales AWS válidas para el proyecto (región `us-east-2`):

```bash
export AWS_REGION=us-east-2
python scripts/reconcile_cdk.py \
  --llm-provider bedrock \
  --run-cdk-diff \
  --json-out reconciliation_bedrock.json \
  --md-out reconciliation_bedrock.md
```

El script devuelve código de salida `0` si no hay drift de ejecución y `1` si detecta diferencias entre CDK y los recursos reales de AWS. Nunca ejecuta `cdk deploy`.

### Paso C — `cdk diff` reproducible directo (solo lectura con `--no-change-set`)

1. **Contra la línea base actual (sin crear endpoint GPU ni change set):**

```bash
cd infrastructure
AWS_REGION=us-east-2 AWS_DEFAULT_REGION=us-east-2 CDK_DEFAULT_REGION=us-east-2 LLM_PROVIDER=bedrock \
  npx --yes aws-cdk@2 diff CommunityPulseStack --no-change-set --app "$(which python) app.py"
```

2. **Vista previa del despliegue GPU (solo después de reconciliar la línea base y confirmar cuota de `ml.g5.xlarge`):**

```bash
cd infrastructure
AWS_REGION=us-east-2 AWS_DEFAULT_REGION=us-east-2 CDK_DEFAULT_REGION=us-east-2 LLM_PROVIDER=sagemaker \
  npx --yes aws-cdk@2 diff CommunityPulseStack --no-change-set --app "$(which python) app.py"
```

---

## 4. Lista de verificación antes de cualquier `cdk deploy`

1. Confirmar la región del proyecto (`us-east-2`) con `aws sts get-caller-identity` y `~/.aws/config`.
2. Revisar el informe de `scripts/reconcile_cdk.py --llm-provider bedrock` y anotar cualquier diferencia real en `EndpointConfigName`, memoria/concurrencia serverless, `HF_MODEL_ID` o variables de entorno de Lambda.
3. Si se va a modificar el modelo de sentimiento (por ejemplo, futura adopción de `twitter-xlm-roberta-base-sentiment`) o su configuración serverless, migrar primero `SentimentModel` y `SentimentEndpointConfig` a nombres generados por CloudFormation en un despliegue controlado (igual que `InsightsLlmModel` e `InsightsLlmEndpointConfig`).
4. Confirmar que el código de `backend/lambda/` coincide con lo que debe desplegarse antes de sobrescribir el paquete subido manualmente por CLI.
5. No activar `LLM_PROVIDER=sagemaker` hasta confirmar cuota de GPU (`ml.g5.xlarge for endpoint usage >= 1`) y presupuesto horario activo.
