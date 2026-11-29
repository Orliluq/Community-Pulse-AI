import { describe, expect, it } from 'vitest';
import {
  assertAnalysisShape,
  buildReportModel,
  describeSource,
  formatSigned,
  netSentiment,
  sentimentTone,
  validateAnalysisResponse,
} from '../utils/reportModel';
import { makeResponse } from './fixtures';

const ctx = {
  runTitle: 'Town Hall',
  generatedAt: new Date('2026-11-29T19:00:00Z'),
  usingCustomApi: true,
  filterLowConfidence: false,
  confidenceThreshold: 0.7,
  history: [],
};

describe('net sentiment helpers', () => {
  it('computes and formats the net score', () => {
    expect(netSentiment({ positive_pct: 53.33, negative_pct: 46.67 })).toBe(7);
    expect(formatSigned(7)).toBe('+7');
    expect(formatSigned(-3)).toBe('-3');
    expect(formatSigned(0)).toBe('0');
  });

  it.each([
    [70, 10, 'Strongly positive'],
    [10, 70, 'Predominantly critical'],
    [45, 30, 'Moderately positive'],
    [30, 45, 'Leaning negative'],
    [33, 33, 'Balanced'],
  ])('tone for %s%% positive / %s%% negative', (pos, neg, tone) => {
    expect(sentimentTone(pos, neg)).toBe(tone);
  });
});

describe('describeSource', () => {
  it.each([
    [{ analysis_status: 'complete', insights_provider: 'sagemaker' }, 'Qwen2.5-7B-Instruct'],
    [{ analysis_status: 'complete', insights_provider: 'bedrock' }, 'Bedrock'],
    [{ analysis_status: 'partial', insights_provider: 'sagemaker' }, 'Unavailable'],
    [{ analysis_status: 'demo' }, 'Rule-based'],
    [{ analysis_status: undefined, insights_provider: undefined }, 'Not reported'],
  ] as const)('labels %o', (fields, expected) => {
    const src = describeSource(makeResponse(fields as never), false);
    expect(src.insights).toContain(expected);
  });

  it('never includes a URL or ARN', () => {
    const src = describeSource(makeResponse(), true);
    expect(JSON.stringify(src)).not.toMatch(/https?:\/\/|arn:aws/);
  });
});

describe('buildReportModel', () => {
  it('keeps every comment and flags low confidence', () => {
    const m = buildReportModel(makeResponse(), ctx);
    expect(m.comments).toHaveLength(4);
    expect(m.lowConfidenceCount).toBe(1);
    expect(m.comments[2].lowConfidence).toBe(true);
    expect(m.netScoreLabel).toBe('+25 pts');
    expect(m.warnings).toEqual([]);
  });

  it('computes category stats and the most confident voice', () => {
    const m = buildReportModel(makeResponse(), ctx);
    const pos = m.categories.find((c) => c.label === 'positive')!;
    expect(pos.count).toBe(2);
    expect(pos.avgConfidence).toBeCloseTo(0.95);
    expect(pos.topComment?.text).toBe('The new park is wonderful.');
  });

  it('marks partial runs as having no generative insights', () => {
    const m = buildReportModel(
      makeResponse({ analysis_status: 'partial', main_topics: [], insights: [], suggested_actions: [] }),
      ctx,
    );
    expect(m.hasGenerativeInsights).toBe(false);
  });

  it('falls back to a title derived from the comment count', () => {
    expect(buildReportModel(makeResponse(), { ...ctx, runTitle: '  ' }).runTitle).toBe('Analysis of 4 comments');
  });
});

describe('validateAnalysisResponse', () => {
  it('accepts a consistent response', () => {
    expect(validateAnalysisResponse(makeResponse())).toEqual([]);
  });

  it('rejects non-objects and missing fields', () => {
    expect(validateAnalysisResponse(null)).toHaveLength(1);
    const { summary, ...rest } = makeResponse();
    expect(validateAnalysisResponse(rest)).toContain('Field "summary" must be a string.');
  });

  it('detects invalid labels and scores', () => {
    const r = makeResponse();
    r.comments[0] = { ...r.comments[0], label: 'happy' as never, score: 1.5 };
    const problems = validateAnalysisResponse(r);
    expect(problems.some((p) => p.includes('invalid label'))).toBe(true);
    expect(problems.some((p) => p.includes('0–1'))).toBe(true);
  });

  it('detects counts and percentages that do not add up', () => {
    const problems = validateAnalysisResponse(makeResponse({ total_comments: 5, positive_pct: 60 }));
    expect(problems.some((p) => p.includes('does not match the 4 comments'))).toBe(true);
    expect(problems.some((p) => p.includes('Percentages add up'))).toBe(true);
  });

  it('accepts rounding drift in percentages', () => {
    const r = makeResponse({
      total_comments: 3,
      positive_count: 1,
      neutral_count: 1,
      negative_count: 1,
      positive_pct: 33.33,
      neutral_pct: 33.33,
      negative_pct: 33.33,
    });
    r.comments = r.comments.filter((c) => c.score !== 0.91);
    expect(validateAnalysisResponse(r)).toEqual([]);
  });

  it('rejects unknown status and provider values', () => {
    const problems = validateAnalysisResponse(
      makeResponse({ analysis_status: 'done' as never, insights_provider: 'openai' as never }),
    );
    expect(problems).toHaveLength(2);
  });

  it('assertAnalysisShape throws only on structural problems', () => {
    expect(() => assertAnalysisShape({})).toThrow(/invalid analysis response/);
    expect(assertAnalysisShape(makeResponse({ total_comments: 9 })).total_comments).toBe(9);
  });
});
