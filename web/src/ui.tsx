import { AlertCircle, LoaderCircle, Workflow } from "lucide-react";
import type { ReactNode } from "react";
import { ApiError } from "./api";
import type { Intent, Status } from "./api";

export const statusLabels: Record<Status, string> = {
  queued: "Queued",
  running: "Running",
  awaiting_approval: "Needs approval",
  completed: "Completed",
  escalated: "Escalated",
  failed: "Failed",
};

export const intentLabels: Record<Intent, string> = {
  order_inquiry: "Order inquiry",
  refund_request: "Refund request",
};

const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const date = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
const time = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit", second: "2-digit" });

export const formatMoney = (cents: number) => money.format(cents / 100);
export const formatDate = (value: string) => date.format(new Date(value));
export const formatTime = (value: string) => time.format(new Date(value));
export const formatCode = (value: string) => value.replaceAll("_", " ");

export function Brand() {
  return (
    <div className="brand">
      <span className="brand-mark"><Workflow size={20} aria-hidden="true" /></span>
      <span className="brand-name">Reliant<span>AI</span></span>
    </div>
  );
}

export function StatusPill({ status }: { status: Status }) {
  return <span className={`pill ${status}`}><i />{statusLabels[status]}</span>;
}

export function Loading({ children }: { children: ReactNode }) {
  return <p className="loading" role="status"><LoaderCircle size={16} aria-hidden="true" />{children}</p>;
}

export function ErrorNotice({ error, retry }: { error: Error; retry?: () => void }) {
  return (
    <div className="error" role="alert">
      <AlertCircle size={16} aria-hidden="true" />
      <div>
        <p>{error.message}</p>
        {error instanceof ApiError && error.requestId && <small>Request {error.requestId}</small>}
        {retry && <button type="button" className="button text-button" onClick={retry}>Try again</button>}
      </div>
    </div>
  );
}
