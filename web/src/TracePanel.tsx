import { useInfiniteQuery } from "@tanstack/react-query";
import { Activity, ArrowUpRight, Check, ChevronDown, CircleDollarSign, FilePlus2, Play, ShieldAlert, Wrench, X } from "lucide-react";
import type { OperatorApi, TraceEvent } from "./api";
import { ErrorNotice, formatCode, formatMoney, formatTime, Loading } from "./ui";

function describe(event: TraceEvent) {
  const d = event.details;
  const tool = typeof d.tool === "string" ? formatCode(d.tool) : "tool";
  const reason = d.reason ?? d.decision_code;
  const detail = typeof reason === "string" ? formatCode(reason) : undefined;
  switch (event.kind) {
    case "case.created": return { label: "Case submitted", icon: FilePlus2 };
    case "run.claimed": return { label: "Worker claimed case", icon: Play };
    case "run.resumed": return { label: "Worker resumed case", text: `Checkpoint ${d.checkpoint}`, icon: Play };
    case "run.recovered": return { label: "Replacement worker took over", text: `Checkpoint ${d.checkpoint}`, icon: Play };
    case "tool.planned": return { label: "Tool planned", text: tool, icon: Wrench };
    case "tool.completed": return {
      label: d.tool === "lookup_order" ? "Order looked up" : d.tool === "check_return_policy" ? "Return policy checked" : "Tool completed",
      text: d.order_status ? String(d.order_status) : detail ?? tool, icon: Wrench,
    };
    case "approval.requested": return {
      label: "Approval requested", text: typeof d.amount_cents === "number" ? formatMoney(d.amount_cents) : detail,
      icon: ShieldAlert, tone: "amber",
    };
    case "approval.approved": return { label: "Refund approved", text: event.actor_id, icon: Check, tone: "mint" };
    case "approval.denied": return { label: "Refund denied", text: event.actor_id, icon: X, tone: "red" };
    case "refund.recorded": return {
      label: "Refund recorded", text: typeof d.amount_cents === "number" ? formatMoney(d.amount_cents) : undefined,
      icon: CircleDollarSign, tone: "mint",
    };
    case "case.escalated": return { label: "Case escalated", text: detail, icon: ArrowUpRight, tone: "amber" };
    case "run.finished": return { label: "Run finished", text: d.outcome ? formatCode(String(d.outcome)) : detail, icon: Check };
    default: return { label: event.kind.replaceAll(/[._]/g, " "), text: detail, icon: Activity };
  }
}

export function TracePanel({ api, caseId }: { api: OperatorApi; caseId: string | null }) {
  const query = useInfiniteQuery({
    queryKey: ["trace", caseId],
    queryFn: ({ pageParam, signal }) => api.trace(caseId!, pageParam, signal),
    initialPageParam: 0,
    getNextPageParam: (page) => page.next_after,
    enabled: caseId !== null,
    refetchInterval: 2_500,
  });
  const events = query.data?.pages.flatMap((page) => page.items) ?? [];
  return (
    <section className="panel trace" aria-labelledby="trace-heading">
      <div className="panel-heading">
        <h2 id="trace-heading"><Activity size={16} aria-hidden="true" />Execution trace</h2>
        {events.length > 0 && <span className="event-count">{events.length} events</span>}
      </div>
      {!caseId && <p className="empty">The selected case’s audit events appear here.</p>}
      {caseId && query.isPending && <Loading>Loading trace…</Loading>}
      {query.error && <ErrorNotice error={query.error} retry={() => void query.refetch()} />}
      {query.isSuccess && !events.length && <p className="empty">No events have been recorded.</p>}
      <ol className="trace-list">
        {events.map((event) => {
          const { label, text, icon: Icon, tone } = describe(event);
          return (
            <li key={event.sequence}>
              <span className={`trace-icon ${tone ?? ""}`}><Icon size={14} aria-hidden="true" /></span>
              <div className="trace-body">
                <div className="trace-top">
                  <span className="trace-label">{label}</span>
                  <time dateTime={event.occurred_at}>{formatTime(event.occurred_at)}</time>
                </div>
                {text && <p className="trace-description">{text}</p>}
                <details>
                  <summary><ChevronDown size={12} aria-hidden="true" />#{event.sequence} · {event.actor_type}</summary>
                  <dl>
                    <div><dt>Event</dt><dd>{event.kind}</dd></div>
                    {event.actor_id && <div><dt>Actor</dt><dd>{event.actor_id}</dd></div>}
                    {Object.entries(event.details).map(([name, value]) => (
                      <div key={name}><dt>{formatCode(name)}</dt><dd>{String(value)}</dd></div>
                    ))}
                  </dl>
                </details>
              </div>
            </li>
          );
        })}
      </ol>
      {query.hasNextPage && <button className="button text-button panel-more" disabled={query.isFetching}
        onClick={() => void query.fetchNextPage()}>Load more events</button>}
    </section>
  );
}
