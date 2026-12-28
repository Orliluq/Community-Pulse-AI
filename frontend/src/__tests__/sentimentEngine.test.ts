import { afterEach, describe, expect, it, vi } from 'vitest';
import { classifyCommentSentiment, pollAnalysisJob, processCommentsPipeline } from '../utils/sentimentEngine';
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

  it('transparently polls when POST /analyze returns HTTP 202', async () => {
    vi.useFakeTimers();
    const jobId = '550e8400-e29b-41d4-a716-446655440000';
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            job_id: jobId,
            status: 'queued',
            poll_after_ms: 200,
            status_url: `/analyze/jobs/${jobId}`,
          }),
          { status: 202 },
        ),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ job_id: jobId, status: 'processing', poll_after_ms: 200 }), { status: 200 }),
      )
      .mockResolvedValueOnce(new Response('', { status: 503 }))
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ job_id: jobId, status: 'completed', result: makeResponse() }), { status: 200 }),
      );
    vi.stubGlobal('fetch', fetchMock);

    const pending = processCommentsPipeline(['Great park!'], 'https://api.example.test/prod');
    await vi.advanceTimersByTimeAsync(2000);
    await expect(pending).resolves.toMatchObject({ total_comments: 4, analysis_status: 'complete' });
    expect(fetchMock).toHaveBeenCalledTimes(4);
    expect(fetchMock.mock.calls[1][0]).toBe(`https://api.example.test/prod/analyze/jobs/${jobId}`);
  });

  it('surfaces job failure during polling', async () => {
    vi.useFakeTimers();
    const jobId = '550e8400-e29b-41d4-a716-446655440001';
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ job_id: jobId, status: 'failed', error: 'Sentiment service unavailable.' }), {
          status: 200,
        }),
      );
    vi.stubGlobal('fetch', fetchMock);

    const pending = pollAnalysisJob(
      'https://api.example.test/prod',
      { job_id: jobId, status: 'queued', poll_after_ms: 100 },
      { timeoutMs: 2000 },
    );
    const assertion = expect(pending).rejects.toThrow('Sentiment service unavailable.');
    await vi.advanceTimersByTimeAsync(500);
    await assertion;
  });

  it('ignores external status_url hosts and times out cleanly', async () => {
    vi.useFakeTimers();
    const jobId = '550e8400-e29b-41d4-a716-446655440002';
    const fetchMock = vi.fn().mockImplementation(async () =>
      new Response(JSON.stringify({ job_id: jobId, status: 'processing', poll_after_ms: 200 }), { status: 200 }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const pending = pollAnalysisJob(
      'https://api.example.test/prod',
      { job_id: jobId, status: 'queued', poll_after_ms: 200, status_url: 'https://evil.example/steal' },
      { timeoutMs: 500 },
    );
    const assertion = expect(pending).rejects.toThrow(/timed out/);
    await vi.advanceTimersByTimeAsync(1000);
    await assertion;
    expect(fetchMock.mock.calls[0][0]).toBe(`https://api.example.test/prod/analyze/jobs/${jobId}`);
  });

  it('aborts an in-flight status request when the polling deadline expires', async () => {
    vi.useFakeTimers();
    const jobId = '550e8400-e29b-41d4-a716-446655440003';
    const fetchMock = vi.fn().mockImplementation(
      (_url: string, init?: RequestInit) =>
        new Promise((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
        }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const pending = pollAnalysisJob(
      'https://api.example.test/prod',
      { job_id: jobId, status: 'queued', poll_after_ms: 100 },
      { timeoutMs: 300 },
    );
    const assertion = expect(pending).rejects.toThrow(/timed out/);
    await vi.advanceTimersByTimeAsync(400);
    await assertion;
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
