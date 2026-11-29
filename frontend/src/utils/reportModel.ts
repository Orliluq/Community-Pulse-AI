import { AnalysisResponse, AnalysisSessionPoint, CommentResult, SentimentLabel } from '../types';

export const SENTIMENT_ORDER: SentimentLabel[] = ['positive', 'neutral', 'negative'];
const VALID_LABELS = new Set<string>(SENTIMENT_ORDER);
const PCT_TOLERANCE = 1.5;

export interface ReportContext {
  runTitle: string;
  generatedAt: Date;
  usingCustomApi: boolean;
  filterLowConfidence: boolean;
  confidenceThreshold: number;
  history: AnalysisSessionPoint[];
}

export interface ReportSource {
  pipeline: string;
  classifier: string;
  insights: string;
  statusLabel: string;
  statusNote: string;
}

export interface CategoryBreakdown {
  label: SentimentLabel;
  count: number;
  pct: number;
  avgConfidence: number;
  topComment: CommentResult | null;
}

export interface ReportModel {
  runTitle: string;
  generatedAtLabel: string;
  reportId: string;
  netScore: number;
  netScoreLabel: string;
  tone: string;
  headline: string;
  source: ReportSource;
  categories: CategoryBreakdown[];
  avgConfidence: number;
  lowConfidenceCount: number;
  thresholdPct: number;
  filterLowConfidence: boolean;
  comments: Array<CommentResult & { index: number; lowConfidence: boolean }>;
  history: AnalysisSessionPoint[];
  hasGenerativeInsights: boolean;
  warnings: string[];
}

export function netSentiment(stats: Pick<AnalysisResponse, 'positive_pct' | 'negative_pct'>): number {
  return Math.round(stats.positive_pct - stats.negative_pct);
}

export function formatSigned(value: number): string {
  return value > 0 ? `+${value}` : `${value}`;
}

export function sentimentTone(positivePct: number, negativePct: number): string {
  if (positivePct >= 60) return 'Strongly positive';
  if (negativePct >= 60) return 'Predominantly critical';
  if (positivePct > negativePct) return 'Moderately positive';
  if (negativePct > positivePct) return 'Leaning negative';
  return 'Balanced';
}

export function describeSource(result: AnalysisResponse, usingCustomApi: boolean): ReportSource {
  const status = result.analysis_status;
  if (status === 'demo') {
    return {
      pipeline: 'Built-in local engine (no AWS inference)',
      classifier: 'Keyword lexicon emulating RoBERTa 3-class output',
      insights: 'Rule-based local summary',
      statusLabel: 'Local demo',
      statusNote: 'Results were simulated in the browser. No AWS service was called.',
    };
  }
  const pipeline = usingCustomApi ? 'Custom AWS API (API Gateway → Lambda)' : 'AWS API (API Gateway → Lambda)';
  const classifier = 'CardiffNLP twitter-roberta-base-sentiment · SageMaker Serverless';
  if (status === 'partial') {
    return {
      pipeline,
      classifier,
      insights: 'Unavailable for this run',
      statusLabel: 'Sentiment only',
      statusNote:
        'Sentiment classification completed, but the generative model did not return insights for this run.',
    };
  }
  if (status === 'complete') {
    const insights =
      result.insights_provider === 'bedrock'
        ? 'Amazon Bedrock · Nova Lite'
        : 'Qwen2.5-7B-Instruct · SageMaker real-time (GPU)';
    return {
      pipeline,
      classifier,
      insights,
      statusLabel: 'Complete',
      statusNote: 'Sentiment classification and generative insights completed.',
    };
  }
  return {
    pipeline,
    classifier,
    insights: 'Not reported by the API',
    statusLabel: 'Source not reported',
    statusNote: 'The response does not identify which pipeline produced these results.',
  };
}

function average(values: number[]): number {
  if (values.length === 0) return 0;
  return values.reduce((a, b) => a + b, 0) / values.length;
}

export function buildReportModel(result: AnalysisResponse, ctx: ReportContext): ReportModel {
  const net = netSentiment(result);
  const tone = sentimentTone(result.positive_pct, result.negative_pct);
  const comments = result.comments.map((c, i) => ({
    ...c,
    index: i + 1,
    lowConfidence: c.score < ctx.confidenceThreshold,
  }));

  const pctByLabel: Record<SentimentLabel, number> = {
    positive: result.positive_pct,
    neutral: result.neutral_pct,
    negative: result.negative_pct,
  };
  const countByLabel: Record<SentimentLabel, number> = {
    positive: result.positive_count,
    neutral: result.neutral_count,
    negative: result.negative_count,
  };

  const categories = SENTIMENT_ORDER.map((label) => {
    const items = result.comments.filter((c) => c.label === label);
    const top = items.reduce<CommentResult | null>(
      (best, c) => (best === null || c.score > best.score ? c : best),
      null,
    );
    return {
      label,
      count: countByLabel[label],
      pct: pctByLabel[label],
      avgConfidence: average(items.map((c) => c.score)),
      topComment: top,
    };
  });

  const hasGenerativeInsights =
    result.analysis_status !== 'partial' &&
    (result.insights.length > 0 || result.suggested_actions.length > 0 || result.main_topics.length > 0);

  const total = result.total_comments;
  const headline =
    total === 0
      ? 'No comments were analyzed'
      : `${tone} pulse across ${total} ${total === 1 ? 'voice' : 'voices'}`;

  const stamp = ctx.generatedAt.toISOString().replace(/[-:]/g, '').slice(0, 13);

  return {
    runTitle: ctx.runTitle.trim() || `Analysis of ${total} comments`,
    generatedAtLabel: ctx.generatedAt.toLocaleString(),
    reportId: `CPA-${stamp}-${total}`,
    netScore: net,
    netScoreLabel: `${formatSigned(net)} pts`,
    tone,
    headline,
    source: describeSource(result, ctx.usingCustomApi),
    categories,
    avgConfidence: average(result.comments.map((c) => c.score)),
    lowConfidenceCount: comments.filter((c) => c.lowConfidence).length,
    thresholdPct: Math.round(ctx.confidenceThreshold * 100),
    filterLowConfidence: ctx.filterLowConfidence,
    comments,
    history: ctx.history,
    hasGenerativeInsights,
    warnings: validateAnalysisResponse(result),
  };
}

/**
 * Returns human-readable problems found in an API response; an empty list
 * means the response is internally consistent and safe to render.
 */
export function validateAnalysisResponse(value: unknown): string[] {
  const problems = analysisShapeProblems(value);
  if (problems.length > 0) return problems;
  return analysisConsistencyProblems(value as Record<string, unknown>);
}

/** Throws when a response is missing fields the dashboard and report need. */
export function assertAnalysisShape(value: unknown): AnalysisResponse {
  const problems = analysisShapeProblems(value);
  if (problems.length > 0) {
    throw new Error(`The API returned an invalid analysis response: ${problems.slice(0, 3).join(' ')}`);
  }
  return value as AnalysisResponse;
}

function analysisShapeProblems(value: unknown): string[] {
  const problems: string[] = [];
  if (typeof value !== 'object' || value === null) return ['Response is not a JSON object.'];
  const r = value as Record<string, unknown>;

  const numberFields = [
    'total_comments',
    'positive_count',
    'neutral_count',
    'negative_count',
    'positive_pct',
    'neutral_pct',
    'negative_pct',
  ];
  for (const f of numberFields) {
    if (typeof r[f] !== 'number' || !Number.isFinite(r[f] as number) || (r[f] as number) < 0) {
      problems.push(`Field "${f}" must be a non-negative number.`);
    }
  }
  if (typeof r.summary !== 'string') problems.push('Field "summary" must be a string.');
  for (const f of ['main_topics', 'insights', 'suggested_actions']) {
    if (!Array.isArray(r[f]) || !(r[f] as unknown[]).every((x) => typeof x === 'string')) {
      problems.push(`Field "${f}" must be a list of strings.`);
    }
  }
  if (!Array.isArray(r.comments)) {
    problems.push('Field "comments" must be a list.');
    return problems;
  }
  const comments = r.comments as unknown[];
  comments.forEach((c, i) => {
    const item = c as Record<string, unknown>;
    if (typeof item?.text !== 'string') problems.push(`Comment #${i + 1} has no text.`);
    if (typeof item?.label !== 'string' || !VALID_LABELS.has(item.label)) {
      problems.push(`Comment #${i + 1} has an invalid label.`);
    }
    if (typeof item?.score !== 'number' || item.score < 0 || item.score > 1) {
      problems.push(`Comment #${i + 1} has a confidence outside 0–1.`);
    }
  });
  return problems;
}

function analysisConsistencyProblems(r: Record<string, unknown>): string[] {
  const problems: string[] = [];
  const comments = r.comments as CommentResult[];
  const total = r.total_comments as number;
  if (total !== comments.length) {
    problems.push(`total_comments (${total}) does not match the ${comments.length} comments returned.`);
  }
  const counted = (r.positive_count as number) + (r.neutral_count as number) + (r.negative_count as number);
  if (counted !== total) problems.push(`Sentiment counts add up to ${counted}, expected ${total}.`);
  for (const label of SENTIMENT_ORDER) {
    const actual = comments.filter((c) => c.label === label).length;
    if (actual !== r[`${label}_count`]) {
      problems.push(`${label}_count does not match the labels of the returned comments.`);
    }
  }
  if (total > 0) {
    const pctSum = (r.positive_pct as number) + (r.neutral_pct as number) + (r.negative_pct as number);
    if (Math.abs(pctSum - 100) > PCT_TOLERANCE) {
      problems.push(`Percentages add up to ${pctSum.toFixed(2)}%, expected 100%.`);
    }
  }
  const status = r.analysis_status;
  if (status !== undefined && !['complete', 'partial', 'demo'].includes(status as string)) {
    problems.push('Field "analysis_status" has an unknown value.');
  }
  const provider = r.insights_provider;
  if (provider !== undefined && provider !== null && !['sagemaker', 'bedrock'].includes(provider as string)) {
    problems.push('Field "insights_provider" has an unknown value.');
  }
  return problems;
}
