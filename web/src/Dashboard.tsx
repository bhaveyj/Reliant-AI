import { useInfiniteQuery, useIsFetching, useQuery, useQueryClient } from "@tanstack/react-query";
import { ListFilter, LogOut, Plus, RefreshCw, Search } from "lucide-react";
import { useEffect, useState } from "react";
import { statuses } from "./api";
import type { Case, OperatorApi, Status } from "./api";
import { CaseDetail } from "./CaseDetail";
import { MetricsPanel } from "./MetricsPanel";
import { NewCaseDialog } from "./NewCaseDialog";
import { TracePanel } from "./TracePanel";
import { Brand, ErrorNotice, formatDate, intentLabels, Loading, statusLabels, StatusPill } from "./ui";

export function Dashboard({ api, signOut }: { api: OperatorApi; signOut: () => void }) {
  const queryClient = useQueryClient();
  const refreshing = useIsFetching() > 0;
  const [status, setStatus] = useState<Status | "">("");
  const [selected, setSelected] = useState<string | null>(null);
  const [showIntake, setShowIntake] = useState(false);
  const queue = useInfiniteQuery({
    queryKey: ["queue", status],
    queryFn: ({ pageParam, signal }) => api.list(status, pageParam, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    refetchInterval: 5_000,
  });
  const firstId = queue.data?.pages[0]?.items[0]?.id;
  useEffect(() => {
    if (firstId) setSelected((current) => current ?? firstId);
  }, [firstId]);
  const current = useQuery({
    queryKey: ["case", selected],
    queryFn: ({ signal }) => api.detail(selected!, signal),
    enabled: selected !== null,
    refetchInterval: 2_000,
  });

  function caseChanged(updated: Case) {
    // Stop read requests started before the mutation from overwriting the new state.
    void queryClient.cancelQueries({ queryKey: ["case", updated.id], exact: true }).then(() => {
      queryClient.setQueryData(["case", updated.id], updated);
    });
    for (const queryKey of [["queue"], ["trace", updated.id], ["metrics"]]) {
      void queryClient.invalidateQueries({ queryKey });
    }
  }

  return (
    <>
      <header className="app-header">
        <div className="header-inner">
          <Brand /><span className="header-label">Operator console</span>
          <div className="header-actions">
            <span className="connection"><i />Connected</span>
            <button className="button icon-button" onClick={signOut} aria-label="Disconnect" title="Disconnect">
              <LogOut size={17} aria-hidden="true" />
            </button>
          </div>
        </div>
      </header>
      <main className="workspace">
        <div className="page-heading">
          <h1>Support operations</h1>
          <div className="heading-actions">
            <button className="button secondary" onClick={() => void queryClient.invalidateQueries()}>
              <RefreshCw className={refreshing ? "spin" : undefined} size={16} aria-hidden="true" />Refresh
            </button>
            <button className="button primary" onClick={() => setShowIntake(true)}>
              <Plus size={18} aria-hidden="true" />New case
            </button>
          </div>
        </div>
        <MetricsPanel api={api} />
        <div className="work-grid">
          <section className="panel queue" aria-labelledby="queue-heading">
            <div className="panel-heading">
              <h2 id="queue-heading">Case queue</h2>
              <label className="filter-select">
                <ListFilter size={14} aria-hidden="true" />
                <select aria-label="Filter cases by status" value={status} onChange={(event) => setStatus(event.target.value as Status | "")}>
                  <option value="">All statuses</option>
                  {statuses.map((state) => <option key={state} value={state}>{statusLabels[state]}</option>)}
                </select>
              </label>
            </div>
            {queue.isPending && <Loading>Loading cases…</Loading>}
            {queue.error && <ErrorNotice error={queue.error} retry={() => void queue.refetch()} />}
            {queue.isSuccess && !queue.data.pages[0]?.items.length && <p className="empty">No cases match this status.</p>}
            <ul className="queue-list">
              {queue.data?.pages.flatMap((page) => page.items).map((item) => (
                <li key={item.id}>
                  <button className="queue-item" onClick={() => setSelected(item.id)}
                    aria-current={selected === item.id ? "true" : undefined}>
                    <span className="queue-item-top">
                      <span className="order-name">{item.order_ref ?? "No order reference"}</span>
                      <StatusPill status={item.status} />
                    </span>
                    <span className="queue-item-bottom">
                      <span>{intentLabels[item.intent]}</span><time dateTime={item.created_at}>{formatDate(item.created_at)}</time>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
            {queue.hasNextPage && (
              <button className="button text-button panel-more" disabled={queue.isFetching}
                onClick={() => void queue.fetchNextPage()}>Load more cases</button>
            )}
          </section>
          {selected ? (
            <section className="panel case-panel" aria-label="Case detail">
              {current.isPending && <Loading>Loading case…</Loading>}
              {current.error && <ErrorNotice error={current.error} retry={() => void current.refetch()} />}
              {current.data && <CaseDetail key={selected} item={current.data} api={api} onChanged={caseChanged} />}
            </section>
          ) : (
            <section className="panel detail-empty" aria-label="Case detail">
              <Search size={23} aria-hidden="true" /><p>Select a case to inspect its details.</p>
            </section>
          )}
          <TracePanel api={api} caseId={selected} />
        </div>
      </main>
      <NewCaseDialog open={showIntake} close={() => setShowIntake(false)} api={api}
        onCreated={(item) => { setStatus(""); setSelected(item.id); setShowIntake(false); caseChanged(item); }} />
    </>
  );
}
