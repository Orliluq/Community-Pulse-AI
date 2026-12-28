# Protocolo de evaluación con datos reales — Community Pulse AI

Este documento define el protocolo operativo y técnico para construir un conjunto de evaluación con **comentarios reales de comunidad** que complemente al piloto sintético (`evaluation/datasets/sentiment_pilot_bilingual.csv`) antes de promover un cambio de modelo a producción.

---

## 1. Principios y gobernanza de datos

1. **Consentimiento explícito obligatorio (`opt-in`):**
   - Solo se admiten comentarios recopilados con consentimiento informado y verificable para evaluación de modelos.
   - No se permite scraping de redes sociales, foros o formularios sin autorización expresa.
   - Cada registro conserva un `consent_id` seudonimizado (fuera del repositorio Git) que permite atender solicitudes de retiro/eliminación.
2. **Privacidad y no publicación en Git:**
   - Los datos reales crudos y procesados viven únicamente en `evaluation/datasets/real/` (ignorado por `.gitignore`) o en almacenamiento privado cifrado.
   - Nunca se suben comentarios reales, tablas de correspondencia `consent_id ↔ persona` ni hojas con PII al repositorio.
3. **Separación de idiomas:**
   - Toda métrica debe reportarse por separado para `en` y `es` (y cualquier otro idioma futuro), evitando que una métrica combinada oculte degradaciones por idioma.

---

## 2. Esquema de ingesta y desidentificación

### 2.1. Ingesta consentida (`raw_consent_intake_template.csv`)

Columnas obligatorias: `record_id,consent_id,consent_verified,collected_at,source_channel,language,raw_text`.

- El script `evaluation/scripts/prepare_real_dataset.py deidentify` **rechaza** cualquier fila con `consent_verified != true` o sin `consent_id`.
- El texto bruto se guarda fuera de Git y se elimina una vez verificada la desidentificación.

### 2.2. Reglas de desidentificación

1. **Sustitución automática determinista:**
   - Correos electrónicos → `[EMAIL]`
   - Teléfonos (formatos internacionales y locales) → `[PHONE]`
   - URLs (`http://`, `https://`, `www.`) → `[URL]`
   - Menciones / usuarios (`@handle`) → `[HANDLE]`
   - Secuencias numéricas de identificación (≥ 7 dígitos consecutivos, p. ej. cédulas, expedientes, tarjetas) → `[ID]`
2. **Revisión humana obligatoria (gate previo a anotación):**
   - Las expresiones regulares no detectan nombres propios, direcciones textuales ni referencias indirectas a vecinos o funcionarios.
   - Un revisor independiente debe inspeccionar los comentarios desidentificados (priorizando los marcados con `needs_manual_pii_review=true`) y sustituir nombres propios o ubicaciones identificables por `[PERSON]` o `[LOCATION]` antes de distribuir las hojas a los anotadores.

---

## 3. Rúbrica de anotación multi-revisor

Cada comentario desidentificado debe ser anotado de forma **ciega e independiente** por al menos **2 revisores** (idealmente **3** para desempate natural), usando la plantilla `evaluation/templates/annotation_sheet_template.csv`.

### 3.1. Definición de clases (`positive`, `neutral`, `negative`)

| Etiqueta | Criterio | Casos límite críticos (aprendidos en Fase 1) |
|---|---|---|
| `positive` | Expresa satisfacción, agradecimiento, elogio o impacto favorable claro. | "El parque quedó muy bien, gracias al equipo." |
| `neutral` | Solicitud de información, observación equilibrada o propuesta sin carga valorativa clara. | "La biblioteca abre a las 9:00 los sábados." |
| `negative` | Expresa insatisfacción, frustración, deterioro o **queja operativa en tono factual**. | "La calle sigue sin alumbrado desde hace tres semanas." (es `negative`, no `neutral`). |

### 3.2. Reglas para casos difíciles

- **Quejas operativas factuales:** Si reporta una falla, demora o problema no resuelto en un servicio comunitario sin tono emocional explícito, etiquetar como `negative` (en la Fase 1, los 5 errores del modelo XLM-RoBERTa fueron quejas operativas clasificadas como `neutral`).
- **Sentimiento mixto:** Etiquetar según la intención predominante o la acción que exige el comentario; registrar `mixed` en la columna `notes` para análisis de errores por subgrupo.
- **Sarcasmo e ironía:** Etiquetar por la intención real del autor, nunca por las palabras literales; anotar `sarcasm` en `notes`.
- **Jerga regional / cambio de código (`es`/`en`):** Asignar el idioma dominante en `language` y marcar `code_switching` o `regional_slang` en `notes`.

### 3.3. Acuerdo entre anotadores (IAA) y adjudicación

- **2 anotadores:** se calcula **Cohen's κ** (`cohens_kappa`) y porcentaje de acuerdo exacto.
- **≥ 3 anotadores (mismo número de anotaciones por ítem):** se calcula **Fleiss' κ** (`fleiss_kappa`).
- **Umbral mínimo de calidad:** **κ ≥ 0.75** global y por idioma. Si κ < 0.75, se refina la rúbrica con ejemplos de desacuerdo antes de continuar la anotación.
- **Adjudicación:** los desacuerdos exportados en `disagreements.csv` nunca se resuelven al azar; un adjudicador senior (o consenso entre revisores) define `expected_label` documentando el criterio.

---

## 4. Conjunto de prueba independiente (`test_holdout`)

Para evitar sobreajuste al seleccionar modelos, umbrales o prompts:

1. **Partición estratificada y determinista:** `prepare_real_dataset.py split` divide el conjunto adjudicado por `(language, expected_label)` en:
   - `dev.csv` (70% por defecto): análisis de errores, selección de modelo y ajuste de prompts/umbrales.
   - `test_holdout.csv` (30% por defecto): **conjunto intocable**, sellado con su SHA-256 en `split_manifest.json` (`"holdout_locked": true`).
2. **Sin fuga de datos:** el script valida que no existan `id` ni textos normalizados repetidos entre `dev.csv` y `test_holdout.csv`, ni patrones residuales de PII.
3. **Tamaño mínimo recomendado:** ≥ 300 comentarios reales adjudicados (al menos 150 `en` y 150 `es`, con ≥ 45 registros por idioma en `test_holdout.csv`).
4. **Compatibilidad directa:** tanto `dev.csv` como `test_holdout.csv` usan el esquema exacto `id,language,expected_label,text`, compatible con `evaluation/scripts/compare_local_models.py` y `evaluation/scripts/evaluate_sentiment.py`.

---

## 5. Flujo ejecutable paso a paso

```bash
# 1. Validar consentimiento y desidentificar comentarios reales (fuera de Git)
python evaluation/scripts/prepare_real_dataset.py deidentify \
  --input evaluation/datasets/real/raw_intake.csv \
  --output evaluation/datasets/real/deidentified.csv \
  --report evaluation/datasets/real/deidentify_audit.json

# 2. Tras revisión manual de PII y anotación ciega por >=2 revisores, calcular IAA y adjudicar
python evaluation/scripts/prepare_real_dataset.py adjudicate \
  --inputs evaluation/datasets/real/annotator_1.csv evaluation/datasets/real/annotator_2.csv \
  --consensus-output evaluation/datasets/real/consensus.csv \
  --disagreements-output evaluation/datasets/real/disagreements.csv \
  --report evaluation/datasets/real/agreement_report.json

# 3. Una vez resueltos los desacuerdos en gold.csv, generar dev + test_holdout sellado con SHA-256
python evaluation/scripts/prepare_real_dataset.py split \
  --input evaluation/datasets/real/gold.csv \
  --output-dir evaluation/datasets/real/splits \
  --holdout-ratio 0.30 \
  --seed 42
```
