export const statuses = ["queued", "running", "awaiting_approval", "completed", "escalated", "failed"] as const;
export type Status = typeof statuses[number];
export type Intent = "order_inquiry" | "refund_request";
export type Decision = "approve" | "deny";

export interface Submission {
  customer_ref: string;
  order_ref: string | null;
  intent: Intent;
  message: string;
}

export interface Approval {
  id: string;
  order_ref: string;
  amount_cents: number;
  status: "pending" | "approved" | "denied";
  decided_at: string | null;
  decided_by: string | null;
  decision_note: string | null;
}

export interface Refund {
  id: string;
  order_ref: string;
  amount_cents: number;
  created_at: string;
}

export interface Case extends Submission {
  id: string;
  run_id: string;
  status: Status;
  outcome: "order_status" | "refunded" | "referred" | "system_error" | null;
  resolution_code: string | null;
  reply: string | null;
  approval: Approval | null;
  refund: Refund | null;
  recoveries: number;
  created_at: string;
  updated_at: string;
  finished_at: string | null;
}

interface CasePage {
  items: Case[];
  next_cursor: string | null;
}

export interface TraceEvent {
  sequence: number;
  kind: string;
  actor_type: "operator" | "worker" | "system";
  actor_id: string | null;
  occurred_at: string;
  details: Record<string, string | number | boolean>;
}

interface TracePage {
  items: TraceEvent[];
  next_after: number | null;
}

export interface Metrics {
  since: string;
  generated_at: string;
  case_count: number;
  status_counts: Record<Status, number>;
  recovered_runs: number;
  p95_elapsed_ms: number | null;
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code?: string,
    readonly requestId?: string,
  ) {
    super(message);
  }
}

interface ErrorEnvelope {
  message?: string;
  code?: string;
  request_id?: string;
}

export function operatorApi(token: string, unauthorized: () => void) {
  async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
    const headers = new Headers(options.headers);
    headers.set("Authorization", `Bearer ${token}`);
    if (options.body) headers.set("Content-Type", "application/json");

    let response: Response;
    try {
      response = await fetch(`/v1${path}`, { ...options, headers, cache: "no-store", redirect: "error" });
    } catch (error) {
      if (options.signal?.aborted) throw error;
      throw new ApiError("Could not reach the operator API. Check the connection and try again.", 0);
    }
    if (!response.ok) {
      const error: ErrorEnvelope | null = await response.json().catch(() => null);
      if (response.status === 401) unauthorized();
      throw new ApiError(error?.message ?? "The operator API could not complete the request.", response.status, error?.code, error?.request_id);
    }
    return response.json() as Promise<T>;
  }

  function list(status: Status | "", cursor: string | null, signal: AbortSignal) {
    const query = new URLSearchParams({ limit: "12" });
    if (status) query.set("status", status);
    if (cursor) query.set("cursor", cursor);
    return request<CasePage>(`/cases?${query}`, { signal });
  }

  return {
    list,
    create: (submission: Submission, key: string) => request<Case>("/cases", {
      method: "POST",
      headers: { "Idempotency-Key": key },
      body: JSON.stringify(submission),
    }),
    detail: (id: string, signal: AbortSignal) => request<Case>(`/cases/${id}`, { signal }),
    decide: (id: string, approvalId: string, decision: Decision, note: string | null) =>
      request<Case>(`/cases/${id}/approvals/${approvalId}/decision`, {
        method: "POST", body: JSON.stringify({ decision, note }),
      }),
    trace: (id: string, after: number, signal: AbortSignal) =>
      request<TracePage>(`/cases/${id}/trace?after=${after}&limit=25`, { signal }),
    metrics: (since: string, signal: AbortSignal) =>
      request<Metrics>(`/metrics?${new URLSearchParams({ since })}`, { signal }),
  };
}

export type OperatorApi = ReturnType<typeof operatorApi>;
