import { useQuery } from "@tanstack/react-query";
import { Clock3, Gauge, Inbox, RotateCcw, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { statuses } from "./api";
import type { OperatorApi } from "./api";
import { ErrorNotice, Loading, statusLabels } from "./ui";

function elapsed(ms: number | null) {
  if (ms === null) return "—";
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`;
}

export function MetricsPanel({ api }: { api: OperatorApi }) {
  const [days, setDays] = useState(7);
  const query = useQuery({
    queryKey: ["metrics", days],
    queryFn: ({ signal }) => api.metrics(new Date(Date.now() - days * 86_400_000).toISOString(), signal),
    refetchInterval: 5_000,
  });
  const metrics = query.data;
  const cards = metrics && [
    { title: "Total cases", value: metrics.case_count, icon: Inbox, tone: "mint" },
    { title: "Awaiting approval", value: metrics.status_counts.awaiting_approval, icon: ShieldCheck, tone: "amber" },
    { title: "Recovered runs", value: metrics.recovered_runs, icon: RotateCcw, tone: "violet" },
    { title: "p95 case time", value: elapsed(metrics.p95_elapsed_ms), icon: Gauge, tone: "blue" },
  ];

  return (
    <section className="metrics" aria-labelledby="metrics-heading">
      <div className="section-heading">
        <h2 id="metrics-heading">Workflow metrics</h2>
        <label className="filter-select">
          <Clock3 size={14} aria-hidden="true" />
          <select aria-label="Metrics time window" value={days} onChange={(event) => setDays(Number(event.target.value))}>
            <option value={7}>Last 7 days</option>
            <option value={1}>Last 24 hours</option>
          </select>
        </label>
      </div>
      {query.isPending && <Loading>Loading metrics…</Loading>}
      {query.error && <ErrorNotice error={query.error} retry={() => void query.refetch()} />}
      {metrics && cards && (
        <>
          <div className="metric-grid">
            {cards.map(({ title, value, icon: Icon, tone }) => (
              <div className="metric-card" key={title}>
                <div className="metric-label"><span className={`metric-icon ${tone}`}><Icon size={17} aria-hidden="true" /></span>{title}</div>
                <p className="metric-value">{value}</p>
              </div>
            ))}
          </div>
          <div className="metric-caption">
            <dl className="metric-breakdown">
              {statuses.filter((state) => state !== "awaiting_approval").map((state) =>
                <div key={state}><dt>{statusLabels[state]}</dt><dd>{metrics.status_counts[state]}</dd></div>
              )}
            </dl>
            <p>Case time includes approval wait.</p>
          </div>
        </>
      )}
    </section>
  );
}
