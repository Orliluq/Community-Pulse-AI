import React from 'react';
import { AnalysisResponse } from '../types';
import { buildReportModel, formatSigned, ReportContext } from '../utils/reportModel';

interface PrintReportProps {
  result: AnalysisResponse;
  context: ReportContext;
}

const LABEL_TEXT = { positive: 'Positive', neutral: 'Neutral', negative: 'Negative' } as const;

const pct = (value: number) => `${Number.isInteger(value) ? value : value.toFixed(2)}%`;
const conf = (value: number) => `${(value * 100).toFixed(1)}%`;

export const PrintReport: React.FC<PrintReportProps> = ({ result, context }) => {
  const m = buildReportModel(result, context);
  const summaryFirst = result.summary.trim().split(/(?<=\.)\s+/)[0];
  const pullQuote =
    m.categories.find((c) => c.label === 'positive')?.topComment ??
    m.categories.find((c) => c.topComment)?.topComment ??
    null;

  return (
    <article className="mag print-only" aria-label="Printable magazine report">
      {/* ===== COVER ===== */}
      <section className="mag-cover">
        <div className="mag-masthead">
          <div className="mag-kicker">Community Intelligence Brief</div>
          <div className="mag-brand">Community Pulse AI</div>
          <div className="mag-issue">
            <span>{m.generatedAtLabel}</span>
            <span>Report {m.reportId}</span>
          </div>
        </div>

        <div className="mag-cover-body">
          <div className="mag-eyebrow">{m.runTitle}</div>
          <h1 className="mag-headline">{m.headline}</h1>
          <p className="mag-dek">{summaryFirst}</p>

          <div className="mag-kpis">
            <div className="mag-kpi mag-kpi-hero">
              <span className="mag-kpi-value">{m.netScoreLabel}</span>
              <span className="mag-kpi-label">Net sentiment · {m.tone}</span>
            </div>
            <div className="mag-kpi">
              <span className="mag-kpi-value">{result.total_comments}</span>
              <span className="mag-kpi-label">Comments analyzed</span>
            </div>
            {m.categories.map((c) => (
              <div key={c.label} className={`mag-kpi mag-kpi-${c.label}`}>
                <span className="mag-kpi-value">{pct(c.pct)}</span>
                <span className="mag-kpi-label">
                  {LABEL_TEXT[c.label]} · {c.count}
                </span>
              </div>
            ))}
          </div>

          <div className="mag-bar" role="img" aria-label="Sentiment distribution">
            {m.categories.map((c) =>
              c.pct > 0 ? (
                <span key={c.label} className={`mag-bar-${c.label}`} style={{ width: `${c.pct}%` }}>
                  {c.pct >= 8 ? pct(c.pct) : ''}
                </span>
              ) : null,
            )}
          </div>
        </div>

        <div className="mag-query">
          <h2 className="mag-section-label">About this query</h2>
          <dl>
            <dt>Run title</dt>
            <dd>{m.runTitle}</dd>
            <dt>Generated</dt>
            <dd>{m.generatedAtLabel}</dd>
            <dt>Comments submitted</dt>
            <dd>{result.total_comments} of 50 allowed per batch</dd>
            <dt>Analysis status</dt>
            <dd>
              <strong>{m.source.statusLabel}</strong> — {m.source.statusNote}
            </dd>
            <dt>Request route</dt>
            <dd>{m.source.pipeline}</dd>
            <dt>Sentiment model</dt>
            <dd>{m.source.classifier}</dd>
            <dt>Generative insights</dt>
            <dd>{m.source.insights}</dd>
            <dt>Confidence threshold</dt>
            <dd>
              {m.thresholdPct}% · low-confidence filter {m.filterLowConfidence ? 'on' : 'off'} ·{' '}
              {m.lowConfidenceCount} below threshold
            </dd>
            <dt>Average confidence</dt>
            <dd>{conf(m.avgConfidence)}</dd>
          </dl>
        </div>

        <div className="mag-contents">
          <h2 className="mag-section-label">Inside this report</h2>
          <ol>
            <li>
              <span>The Story Behind the Numbers</span>
              <em>Executive summary, themes, key insights and recommended actions</em>
            </li>
            <li>
              <span>Data Desk</span>
              <em>Sentiment by category, confidence and session history</em>
            </li>
            <li>
              <span>Every Voice, Classified</span>
              <em>All {m.comments.length} comments with sentiment and confidence</em>
            </li>
          </ol>
        </div>
      </section>

      {/* ===== FEATURE: EXECUTIVE SUMMARY & INSIGHTS ===== */}
      <section className="mag-page">
        <div className="mag-running-head">
          <span>Community Pulse AI</span>
          <span>{m.runTitle}</span>
        </div>

        <h2 className="mag-section-title">The Story Behind the Numbers</h2>
        <div className={result.summary.length > 600 ? 'mag-columns' : 'mag-single'}>
          <p className="mag-dropcap">{result.summary}</p>
        </div>

        {!m.hasGenerativeInsights && (
          <div className="mag-callout">
            <strong>Generative insights unavailable.</strong> {m.source.statusNote} The sentiment results in
            this report remain valid.
          </div>
        )}

        {result.main_topics.length > 0 && (
          <div className="mag-block">
            <h3 className="mag-section-label">Themes on residents' minds</h3>
            <ul className="mag-tags">
              {result.main_topics.map((t) => (
                <li key={t}>{t}</li>
              ))}
            </ul>
          </div>
        )}

        <div className="mag-two-col">
          {result.insights.length > 0 && (
            <div className="mag-block">
              <h3 className="mag-section-label">Key insights</h3>
              <ol className="mag-numbered">
                {result.insights.map((ins, i) => (
                  <li key={i}>{ins}</li>
                ))}
              </ol>
            </div>
          )}
          {result.suggested_actions.length > 0 && (
            <div className="mag-block mag-actions">
              <h3 className="mag-section-label">Recommended actions</h3>
              <ol className="mag-checklist">
                {result.suggested_actions.map((act, i) => (
                  <li key={i}>{act}</li>
                ))}
              </ol>
            </div>
          )}
        </div>

        {pullQuote && <blockquote className="mag-pullquote">“{pullQuote.text}”</blockquote>}
      </section>

      {/* ===== DATA DESK ===== */}
      <section className="mag-page">
        <div className="mag-running-head">
          <span>Data Desk</span>
          <span>{m.reportId}</span>
        </div>
        <h2 className="mag-section-title">Sentiment by Category</h2>

        <table className="mag-table">
          <thead>
            <tr>
              <th>Category</th>
              <th className="num">Comments</th>
              <th className="num">Share</th>
              <th className="num">Avg. confidence</th>
              <th>Most confident voice</th>
            </tr>
          </thead>
          <tbody>
            {m.categories.map((c) => (
              <tr key={c.label}>
                <td>
                  <span className={`mag-dot mag-dot-${c.label}`} /> {LABEL_TEXT[c.label]}
                </td>
                <td className="num">{c.count}</td>
                <td className="num">{pct(c.pct)}</td>
                <td className="num">{c.count > 0 ? conf(c.avgConfidence) : '—'}</td>
                <td className="mag-quote-cell">{c.topComment ? `“${c.topComment.text}”` : '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>

        {m.history.length > 0 && (
          <div className="mag-block">
            <h3 className="mag-section-label">Session history ({m.history.length} runs)</h3>
            <table className="mag-table">
              <thead>
                <tr>
                  <th>#</th>
                  <th>Run</th>
                  <th>Time</th>
                  <th className="num">Comments</th>
                  <th className="num">Positive</th>
                  <th className="num">Neutral</th>
                  <th className="num">Negative</th>
                  <th className="num">Net</th>
                </tr>
              </thead>
              <tbody>
                {m.history.map((h, i) => (
                  <tr key={h.id}>
                    <td>{i + 1}</td>
                    <td>{h.batchName}</td>
                    <td>{new Date(h.timestamp).toLocaleString()}</td>
                    <td className="num">{h.totalComments}</td>
                    <td className="num">{pct(h.positivePct)}</td>
                    <td className="num">{pct(h.neutralPct)}</td>
                    <td className="num">{pct(h.negativePct)}</td>
                    <td className="num">{formatSigned(h.netScore)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {m.warnings.length > 0 && (
          <div className="mag-callout mag-callout-warn">
            <strong>Data consistency checks flagged {m.warnings.length} issue(s):</strong>
            <ul>
              {m.warnings.map((w) => (
                <li key={w}>{w}</li>
              ))}
            </ul>
          </div>
        )}
      </section>

      {/* ===== APPENDIX: EVERY COMMENT ===== */}
      <section className="mag-page">
        <div className="mag-running-head">
          <span>Appendix</span>
          <span>All {m.comments.length} comments</span>
        </div>
        <h2 className="mag-section-title">Every Voice, Classified</h2>
        <table className="mag-table mag-comments">
          <thead>
            <tr>
              <th>#</th>
              <th>Comment</th>
              <th>Sentiment</th>
              <th className="num">Confidence</th>
            </tr>
          </thead>
          <tbody>
            {m.comments.map((c) => (
              <tr key={c.index}>
                <td>{c.index}</td>
                <td>{c.text}</td>
                <td>
                  <span className={`mag-pill mag-pill-${c.label}`}>{LABEL_TEXT[c.label]}</span>
                </td>
                <td className="num">
                  {conf(c.score)}
                  {c.lowConfidence && <span className="mag-low"> low</span>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>

        <div className="mag-colophon">
          <strong>Methodology.</strong> Each comment is classified as positive, neutral or negative by{' '}
          {m.source.classifier}. Percentages are computed over all {result.total_comments} comments; net sentiment =
          positive % − negative %. Comments below the {m.thresholdPct}% confidence threshold are marked “low”.
          Generative insights: {m.source.insights}. Report {m.reportId}.
        </div>
      </section>
    </article>
  );
};
