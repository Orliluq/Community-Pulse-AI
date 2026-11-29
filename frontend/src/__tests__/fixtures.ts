import { AnalysisResponse } from '../types';

export function makeResponse(overrides: Partial<AnalysisResponse> = {}): AnalysisResponse {
  return {
    total_comments: 4,
    positive_count: 2,
    neutral_count: 1,
    negative_count: 1,
    positive_pct: 50,
    neutral_pct: 25,
    negative_pct: 25,
    comments: [
      { text: 'The new park is wonderful.', label: 'positive', score: 0.99 },
      { text: 'Bike lanes feel much safer.', label: 'positive', score: 0.91 },
      { text: 'Library hours are okay.', label: 'neutral', score: 0.62 },
      { text: 'Potholes damaged my car.', label: 'negative', score: 0.97 },
    ],
    summary: 'Sentiment is moderately positive. Parks lead praise while roads draw complaints.',
    main_topics: ['Parks', 'Mobility', 'Roads'],
    insights: ['Parks drive satisfaction.', 'Roads drive complaints.', 'Hours are a neutral ask.'],
    suggested_actions: ['Fix potholes.', 'Extend library hours.', 'Promote bike lanes.'],
    analysis_status: 'complete',
    insights_provider: 'sagemaker',
    ...overrides,
  };
}
