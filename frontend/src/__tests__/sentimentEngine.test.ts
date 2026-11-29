import { afterEach, describe, expect, it, vi } from 'vitest';
import { classifyCommentSentiment, processCommentsPipeline } from '../utils/sentimentEngine';
import { validateAnalysisResponse } from '../utils/reportModel';
import { makeResponse } from './fixtures';

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.useRealTimers();
});

describe('input validation', () => {
  it('requires at least one non-empty comment', async () => {
    await expect(processCommentsPipeline(['  ', ''])).rejects.toThrow(/At least 1 comment/);
  });

  it('rejects more than 50 comments', async () => {
    const many = Array.from({ length: 51 }, (_, i) => `comment ${i}`);
    await expect(processCommentsPipeline(many)).rejects.toThrow(/Maximum 50/);
  });
});

describe('built-in engine', () => {
  it('classifies obvious sentiments', () => {
    expect(classifyCommentSentiment('The park is wonderful').label).toBe('positive');
    expect(classifyCommentSentiment('The noise is unbearable').label).toBe('negative');
    expect(classifyCommentSentiment('Library hours are okay').label).toBe('neutral');
  });

  it('returns a consistent demo response', async () => {
    vi.stubEnv('VITE_API_URL', '');
    const res = await processCommentsPipeline(['The park is wonderful', 'Potholes everywhere', 'Hours are okay']);
    expect(res.analysis_status).toBe('demo');
    expect(validateAnalysisResponse(res)).toEqual([]);
  });
});

describe('AWS API mode', () => {
  it('posts trimmed comments to /analyze and returns the validated body', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(makeResponse()), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    const res = await processCommentsPipeline([' a ', 'b'], 'https://api.example.test/prod/');
    expect(fetchMock).toHaveBeenCalledWith(
      'https://api.example.test/prod/analyze',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ comments: ['a', 'b'] }) }),
    );
    expect(res.insights_provider).toBe('sagemaker');
  });

  it('rejects malformed API bodies', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{"ok":true}', { status: 200 })));
    await expect(processCommentsPipeline(['a'], 'https://api.example.test')).rejects.toThrow(
      /invalid analysis response/,
    );
  });

  it('surfaces API error messages', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(new Response(JSON.stringify({ error: 'Too many comments' }), { status: 400 })),
    );
    await expect(processCommentsPipeline(['a'], 'https://api.example.test')).rejects.toThrow('Too many comments');
  });

  it('retries once after a 504 cold start', async () => {
    vi.useFakeTimers();
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(new Response('', { status: 504 }))
      .mockResolvedValueOnce(new Response(JSON.stringify(makeResponse()), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    const pending = processCommentsPipeline(['a'], 'https://api.example.test');
    await vi.advanceTimersByTimeAsync(3000);
    await expect(pending).resolves.toMatchObject({ total_comments: 4 });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
