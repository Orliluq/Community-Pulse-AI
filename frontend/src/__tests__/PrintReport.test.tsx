// @vitest-environment jsdom
import React from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen, within } from '@testing-library/react';
import { PrintReport } from '../components/PrintReport';
import { makeResponse } from './fixtures';

afterEach(cleanup);

const context = {
  runTitle: 'Q4 Town Hall',
  generatedAt: new Date('2026-11-29T19:00:00Z'),
  usingCustomApi: true,
  filterLowConfidence: true,
  confidenceThreshold: 0.7,
  history: [
    {
      id: '1',
      timestamp: '2026-11-29T18:00:00Z',
      timeLabel: '18:00 (#1)',
      totalComments: 4,
      positivePct: 50,
      neutralPct: 25,
      negativePct: 25,
      netScore: 25,
      batchName: 'Q4 Town Hall',
    },
  ],
};

describe('PrintReport', () => {
  it('prints the query details, KPIs and every section', () => {
    const { container } = render(<PrintReport result={makeResponse()} context={context} />);
    expect(screen.getAllByText('Q4 Town Hall').length).toBeGreaterThan(0);
    expect(screen.getByText('About this query')).toBeTruthy();
    expect(screen.getByText('4 of 50 allowed per batch')).toBeTruthy();
    expect(screen.getAllByText('+25 pts').length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Qwen2.5-7B-Instruct · SageMaker real-time/).length).toBeGreaterThan(0);
    expect(screen.getByText(/70% · low-confidence filter on · 1 below threshold/)).toBeTruthy();
    for (const heading of ['The Story Behind the Numbers', 'Sentiment by Category', 'Every Voice, Classified']) {
      expect(screen.getByRole('heading', { name: heading })).toBeTruthy();
    }
    expect(container.querySelectorAll('.mag-tags li')).toHaveLength(3);
    expect(container.querySelectorAll('.mag-numbered li')).toHaveLength(3);
    expect(container.querySelectorAll('.mag-checklist li')).toHaveLength(3);
  });

  it('lists all comments in the appendix, not only the first page', () => {
    const many = Array.from({ length: 50 }, (_, i) => ({
      text: `Comment number ${i + 1}`,
      label: 'neutral' as const,
      score: 0.8,
    }));
    const result = makeResponse({
      comments: many,
      total_comments: 50,
      positive_count: 0,
      neutral_count: 50,
      negative_count: 0,
      positive_pct: 0,
      neutral_pct: 100,
      negative_pct: 0,
    });
    const { container } = render(<PrintReport result={result} context={context} />);
    const rows = container.querySelectorAll('.mag-comments tbody tr');
    expect(rows).toHaveLength(50);
    expect(within(rows[49] as HTMLElement).getByText('Comment number 50')).toBeTruthy();
  });

  it('explains when generative insights are unavailable', () => {
    render(
      <PrintReport
        result={makeResponse({ analysis_status: 'partial', main_topics: [], insights: [], suggested_actions: [] })}
        context={context}
      />,
    );
    expect(screen.getByText('Generative insights unavailable.')).toBeTruthy();
    expect(screen.queryByText('Recommended actions')).toBeNull();
  });

  it('shows consistency warnings for inconsistent data', () => {
    render(<PrintReport result={makeResponse({ total_comments: 7 })} context={context} />);
    expect(screen.getByText(/Data consistency checks flagged/)).toBeTruthy();
  });

  it('never prints API URLs or AWS ARNs', () => {
    const { container } = render(<PrintReport result={makeResponse()} context={context} />);
    expect(container.textContent).not.toMatch(/https?:\/\/|arn:aws|execute-api|amplifyapp/);
  });
});
