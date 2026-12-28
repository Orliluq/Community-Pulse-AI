# Evaluación Comparativa Multilingüe — Community Pulse AI (Fase 2)

## 1. Objetivo del experimento

Responder con evidencia reproducible y sin costes de AWS a la pregunta central de la Fase 2:

> **¿El modelo multilingüe `cardiffnlp/twitter-xlm-roberta-base-sentiment` mejora realmente la clasificación de comentarios en español sin perjudicar significativamente los resultados en inglés?**

En la evaluación piloto anterior sobre el endpoint desplegado de Amazon SageMaker (`evaluation/BASELINE_RESULTS.md`, 21 de noviembre de 2026), el modelo actual en producción (`cardiffnlp/twitter-roberta-base-sentiment`) obtuvo **91.11%** de exactitud en inglés (41/45), pero solo **33.33%** en español (15/45). Este experimento compara ambos modelos **localmente, bajo el mismo entorno, preprocesamiento, dataset y normalización de etiquetas**, sin modificar la infraestructura de producción ni el dataset original.

---

## 2. Modelos evaluados

| Atributo | Baseline actual | Modelo candidato |
|---|---|---|
| **Identificador HF** | `cardiffnlp/twitter-roberta-base-sentiment` | `cardiffnlp/twitter-xlm-roberta-base-sentiment` |
| **Revisión exacta (commit SHA)** | `daefdd1f6ae931839bce4d0f3db0a1a4265cd50f` | `f2f1202b1bdeb07342385c3f807f9c07cd8f5cf8` |
| **Arquitectura** | `RobertaForSequenceClassification` (`roberta`) | `XLMRobertaForSequenceClassification` (`xlm-roberta`) |
| **Tokenizer** | `RobertaTokenizerFast` (BPE) | `XLMRobertaTokenizerFast` (SentencePiece) |
| **Idiomas de fine-tuning** | Inglés (`tweet_eval`) | Multilingüe — 8 idiomas (Ar, En, Fr, De, Hi, It, **Es**, Pt) |
| **`id2label` en `config.json`** | `{"0": "LABEL_0", "1": "LABEL_1", "2": "LABEL_2"}` | `{"0": "negative", "1": "neutral", "2": "positive"}` |
| **Normalización aplicada** | `normalise_label()` (`LABEL_0→negative`, `LABEL_1→neutral`, `LABEL_2→positive`) | `normalise_label()` (`negative`, `neutral`, `positive`) |
| **`max_length` (truncación)** | `512` (`max_position_embeddings: 514`) | `512` (`max_position_embeddings: 514`) |

Ambos modelos se validaron antes de la inferencia para comprobar que su `id2label` mapea de forma exacta y biyectiva a las tres categorías canónicas (`negative`, `neutral`, `positive`) mediante `backend/lambda/sentiment_aggregator.py:normalise_label`.

---

## 3. Dataset y metodología

### Dataset

- **Archivo:** `evaluation/datasets/sentiment_pilot_bilingual.csv` (sin modificar).
- **Tamaño y balance:** 90 comentarios sintéticos — 45 en inglés (`en`), 45 en español (`es`); 30 `positive`, 30 `neutral`, 30 `negative`; exactamente 15 registros por cada par `(idioma, categoría)`.
- **Integridad SHA-256:**
  - En disco (LF en Linux): `a7594e0e3d739d45677ac3a15761e29f263cc01e3a70509ff1dc3244267546cf`
  - Normalizado a CRLF (checkout Git en Windows): `b8746b08173cc17fe3b1f10b121efbda8b0c89aa3683aa54cfc74b2bb70bd9c0` (idéntico al registrado en `evaluation/BASELINE_RESULTS.md`).

### Metodología de ejecución local

- **Script:** `evaluation/scripts/compare_local_models.py`
- **Dependencias opcionales aisladas:** `evaluation/requirements-local-models.txt` (separadas de `backend/lambda/` para no incorporar PyTorch ni Transformers al paquete Lambda).
- **Entorno de ejecución:** CPU local (`x86_64`, `device="cpu"`), inferencia determinista (`model.eval()`, `torch.no_grad()`), un comentario por invocación secuencial.
- **Preprocesamiento:** `text.strip()` con `truncation=True, max_length=512`, replicando exactamente la ruta de `backend/lambda/sagemaker_client.py`.
- **Versiones registradas:**
  - Python: `3.10.12`
  - PyTorch: `2.14.1+cpu`
  - Transformers: `4.57.6`
  - SentencePiece: `0.2.3`
  - scikit-learn: `1.7.2`
  - matplotlib: `3.10.9`
- **Advertencias metodológicas:**
  1. Las puntuaciones devueltas por ambos modelos son salidas `softmax` sin calibrar y **no deben interpretarse como probabilidades calibradas**.
  2. Las latencias locales en CPU **no son directamente comparables** con las latencias del endpoint serverless de Amazon SageMaker (que incluyen red, cola del servicio y arranques en frío).
  3. Los resultados históricos de SageMaker del 21 de noviembre de 2026 se reportan por separado de la ejecución local del baseline.

---

## 4. Métricas generales

### Comparación justa en el mismo entorno local (n = 90)

| Métrica | Baseline actual (local) | Modelo candidato (local) | Diferencia |
|---|---:|---:|---:|
| **Accuracy overall** | **62.22%** | **94.44%** | **+32.22 pp** |
| **Accuracy English** | **91.11%** | **95.56%** | **+4.44 pp** |
| **Accuracy Spanish** | **33.33%** | **93.33%** | **+60.00 pp** |
| **Macro F1** | **61.80%** | **94.41%** | **+32.60 pp** |
| **English Macro F1** | **91.05%** | **95.54%** | **+4.48 pp** |
| **Spanish Macro F1** | **16.67%** | **93.27%** | **+76.60 pp** |

### Métricas adicionales globales (local, n = 90)

| Métrica | Baseline (local) | Candidato (local) |
|---|---:|---:|
| Predicciones correctas | 56 / 90 | 85 / 90 |
| Predicciones incorrectas | 34 | 5 |
| Precision macro | 0.8017 | 0.9524 |
| Recall macro | 0.6222 | 0.9444 |
| F1 macro | 0.6180 | 0.9441 |
| F1 weighted | 0.6180 | 0.9441 |
| Latencia media local (ms, solo referencia CPU) | 35.02 ms | 20.49 ms |
| Latencia mediana local (ms, solo referencia CPU) | 20.22 ms | 19.07 ms |
| Latencia p95 local (ms, solo referencia CPU) | 52.19 ms | 28.15 ms |

> Nota sobre latencia local: el máximo del baseline (635.38 ms) corresponde a la primera inferencia tras la carga en CPU (calentamiento de caché/operadores); la mediana de ambos modelos ronda ~19–20 ms por comentario en CPU local. Estos valores no representan la latencia de un endpoint SageMaker Serverless.

### Referencia histórica — Baseline ejecutado en AWS SageMaker (separado)

Registrado en `evaluation/BASELINE_RESULTS.md` el **21 de noviembre de 2026** (ejecución `20261121T181929Z`, endpoint `community-pulse-sentiment` en `us-east-2`):

| Subconjunto | Muestras | Correctas | Accuracy (SageMaker) | Accuracy (Baseline local) |
|---|---:|---:|---:|---:|
| Overall | 90 | 56 | 62.22% | 62.22% |
| English | 45 | 41 | 91.11% | 91.11% |
| Spanish | 45 | 15 | 33.33% | 33.33% |

La ejecución local del baseline coincide exactamente en aciertos y matriz de confusión con la ejecución histórica de SageMaker, confirmando la paridad del preprocesamiento y la normalización de etiquetas. Aun así, ambos resultados se mantienen separados porque los entornos de ejecución difieren.

---

## 5. Resultados por idioma

### Inglés (`en`, n = 45)

| Métrica | Baseline (local) | Candidato (local) | Diferencia |
|---|---:|---:|---:|
| Correctas / Incorrectas | 41 / 4 | 43 / 2 | +2 aciertos |
| Accuracy | 91.11% | 95.56% | +4.44 pp |
| Precision macro | 0.9203 | 0.9608 | +0.0404 |
| Recall macro | 0.9111 | 0.9556 | +0.0444 |
| F1 macro | 0.9105 | 0.9554 | +0.0448 |
| F1 weighted | 0.9105 | 0.9554 | +0.0448 |

Matrices de confusión en inglés (filas = esperado, columnas = predicho; orden `negative`, `neutral`, `positive`):

- **Baseline (`en`):** `[[12, 3, 0], [0, 14, 1], [0, 0, 15]]` → `evaluation/results/multilingual_comparison/confusion_matrix_baseline_en.png`
- **Candidato (`en`):** `[[13, 2, 0], [0, 15, 0], [0, 0, 15]]` → `evaluation/results/multilingual_comparison/confusion_matrix_multilingual_en.png`

### Español (`es`, n = 45)

| Métrica | Baseline (local) | Candidato (local) | Diferencia |
|---|---:|---:|---:|
| Correctas / Incorrectas | 15 / 30 | 42 / 3 | +27 aciertos |
| Accuracy | 33.33% | 93.33% | +60.00 pp |
| Precision macro | 0.1111 | 0.9444 | +0.8333 |
| Recall macro | 0.3333 | 0.9333 | +0.6000 |
| F1 macro | 0.1667 | 0.9327 | +0.7660 |
| F1 weighted | 0.1667 | 0.9327 | +0.7660 |

Matrices de confusión en español (filas = esperado, columnas = predicho; orden `negative`, `neutral`, `positive`):

- **Baseline (`es`):** `[[0, 15, 0], [0, 15, 0], [0, 15, 0]]` → `evaluation/results/multilingual_comparison/confusion_matrix_baseline_es.png`
- **Candidato (`es`):** `[[12, 3, 0], [0, 15, 0], [0, 0, 15]]` → `evaluation/results/multilingual_comparison/confusion_matrix_multilingual_es.png`

**Hallazgo clave en español:** el baseline orientado al inglés sufrió un **colapso total hacia la clase `neutral`** (predijo `neutral` para los 45 comentarios en español, obteniendo 0% de recall tanto en `negative` como en `positive`). El modelo candidato elimina por completo este colapso y alcanza un desempeño equilibrado cercano al del inglés (93.33% vs 95.56%).

---

## 6. Resultados por categoría

### Global (n = 90; 30 por categoría)

| Categoría | Baseline P / R / F1 | Candidato P / R / F1 |
|---|---|---|
| **Negative** (30) | 1.0000 / 0.4000 / 0.5714 | 1.0000 / 0.8333 / 0.9091 |
| **Neutral** (30) | 0.4677 / 0.9667 / 0.6304 | 0.8571 / 1.0000 / 0.9231 |
| **Positive** (30) | 0.9375 / 0.5000 / 0.6522 | 1.0000 / 1.0000 / 1.0000 |

### Desglose por idioma y categoría (15 por categoría en cada idioma)

| Idioma | Categoría | Baseline P / R / F1 | Candidato P / R / F1 |
|---|---|---|---|
| English | Negative | 1.0000 / 0.8000 / 0.8889 | 1.0000 / 0.8667 / 0.9286 |
| English | Neutral | 0.8235 / 0.9333 / 0.8750 | 0.8824 / 1.0000 / 0.9375 |
| English | Positive | 0.9375 / 1.0000 / 0.9677 | 1.0000 / 1.0000 / 1.0000 |
| Spanish | Negative | 0.0000 / 0.0000 / 0.0000 | 1.0000 / 0.8000 / 0.8889 |
| Spanish | Neutral | 0.3333 / 1.0000 / 0.5000 | 0.8333 / 1.0000 / 0.9091 |
| Spanish | Positive | 0.0000 / 0.0000 / 0.0000 | 1.0000 / 1.0000 / 1.0000 |

El candidato obtiene **1.0000 de F1 en `positive`** en ambos idiomas, **1.0000 de recall en `neutral`** y **0 inversiones de polaridad** (ningún `negative` fue clasificado como `positive` ni viceversa).

---

## 7. Análisis de errores relevantes

### Cambios registro a registro (Baseline → Candidato)

- **Correctos en ambos modelos:** 55
- **Corregidos por el candidato (incorrecto en baseline → correcto en candidato):** **30** (3 en inglés: `P027`, `P042`, `P044`; 27 en español: los 15 `positive` y 12 de los 15 `negative`).
- **Regresiones del candidato (correcto en baseline → incorrecto en candidato):** **1** (`P040` en inglés).
- **Incorrectos en ambos modelos:** **4** (`P045` en inglés; `P085`, `P089`, `P090` en español).

### Los 5 errores del modelo candidato

Todos los errores del candidato comparten el mismo patrón: **quejas operativas expresadas en tono factual/descriptivo (sin adjetivos emocionales explícitos)** cuya etiqueta esperada es `negative`, pero el modelo predijo `neutral`:

| ID | Idioma | Esperado | Predicho | Score (softmax) | Comentario |
|---|---|---|---|---:|---|
| `P040` | `en` | `negative` | `neutral` | 0.6032 | *"The promised recording has still not been shared."* *(única regresión vs baseline)* |
| `P045` | `en` | `negative` | `neutral` | 0.8112 | *"The study group was announced but nobody shared the meeting details."* |
| `P085` | `es` | `negative` | `neutral` | 0.5123 | *"Todavía no han compartido la grabación que habían prometido."* |
| `P089` | `es` | `negative` | `neutral` | 0.5321 | *"Recibí varios recordatorios del evento después de haber cancelado mi asistencia."* |
| `P090` | `es` | `negative` | `neutral` | 0.7710 | *"Anunciaron el grupo de estudio, pero nunca compartieron los datos de la reunión."* |

Observaciones técnicas:

1. **Simetría bilingüe del error:** `P040`/`P085` (grabación prometida sin compartir) y `P045`/`P090` (grupo de estudio anunciado sin datos de reunión) son traducciones paralelas del mismo caso en inglés y español, lo que indica que el límite actual del modelo es **semántico/pragmático** (queja implícita redactada en tono objetivo), no una debilidad específica del español.
2. **Casos limítrofes en `P085` y `P089`:** los scores softmax (0.5123 y 0.5321) muestran baja separación entre clases en quejas operativas sutiles.

---

## 8. Limitaciones del dataset y del experimento

- **Tamaño reducido (n = 90):** 45 registros por idioma y 15 por celda `(idioma, clase)` ofrecen señal suficiente para detectar el colapso del baseline en español, pero tienen intervalos de confianza amplios para diferencias pequeñas (p. ej., +2 aciertos en inglés).
- **Comentarios sintéticos y limpios:** redactados con estructura clara y etiquetas asignadas por el autor, sin adjudicación independiente por múltiples revisores.
- **Fenómenos reales ausentes:** el piloto no cubre sarcasmo, ironía, sentimientos mixtos (positivos y negativos en el mismo comentario), jerga regional latinoamericana/española, erratas severas, emojis ni alternancia de idiomas (*code-switching*).
- **Dominio de entrenamiento de XLM-T:** el modelo fue ajustado sobre tweets; su comportamiento en comentarios largos o formales de comunidad debe validarse con datos reales consentidos y desidentificados (Fase 5 del plan de trabajo).
- **Diferencia de tamaño y memoria en AWS:** `twitter-xlm-roberta-base-sentiment` (~1.1 GB, vocabulario de 250k tokens) es más pesado que `twitter-roberta-base-sentiment` (~500 MB, vocabulario de 50k tokens), lo cual impacta el tamaño de memoria y el tiempo de arranque en frío en SageMaker Serverless (no medido en este experimento local).

---

## 9. Conclusiones

1. **Respuesta al criterio de éxito:** **Sí.** En el piloto bilingüe de 90 comentarios, `cardiffnlp/twitter-xlm-roberta-base-sentiment` mejora drásticamente la clasificación en español (**33.33% → 93.33% de accuracy**, **+60.00 pp**; **0.1667 → 0.9327 de Macro F1**, **+76.60 pp**) y **no perjudica los resultados en inglés**, sino que los mejora ligeramente (**91.11% → 95.56% de accuracy**, **+4.44 pp**; **0.9105 → 0.9554 de Macro F1**, **+4.48 pp**).
2. **Paridad de integración:** las etiquetas `id2label` del candidato (`negative`, `neutral`, `positive`) ya son compatibles de forma nativa con `backend/lambda/sentiment_aggregator.py:normalise_label`, sin necesidad de cambiar el contrato de la API ni el frontend.
3. **Límite remanente:** los 5 errores restantes son quejas operativas expresadas en tono factual que ambos modelos tienden a clasificar como `neutral`.

---

## 10. Recomendación técnica

**Recomendación:** **Aceptar `cardiffnlp/twitter-xlm-roberta-base-sentiment` como candidato principal para una futura versión de producción**, pero **no desplegar todavía el cambio en AWS** hasta completar dos validaciones previas:

1. **Validación con datos reales consentidos y anotados por varios revisores (Fase 5):** confirmar que la ventaja se mantiene en comentarios comunitarios reales en español e inglés (incluyendo jerga, tono mixto y quejas indirectas), manteniendo un conjunto de prueba independiente.
2. **Prueba de rendimiento y memoria en entorno de staging de SageMaker Serverless:** verificar que la configuración de memoria (actualmente 3072 MB) y el arranque en frío con el contenedor Hugging Face DLC + SentencePiece se mantienen dentro del presupuesto de latencia de API Gateway (~29 s) o tras migrar al flujo asíncrono (Fase 4).

En cumplimiento de las restricciones de la Fase 2, **no se ha modificado el modelo en producción, ni CDK, ni SageMaker, ni el frontend, ni el dataset original**.

---

## Artefactos generados

Todos los artefactos reproducibles de esta ejecución se encuentran en `evaluation/results/multilingual_comparison/`:

- `baseline_predictions.csv`
- `multilingual_predictions.csv`
- `comparison_report.json`
- `comparison_summary.md`
- `confusion_matrix_baseline.png`
- `confusion_matrix_multilingual.png`
- `confusion_matrix_baseline_en.png`
- `confusion_matrix_baseline_es.png`
- `confusion_matrix_multilingual_en.png`
- `confusion_matrix_multilingual_es.png`
