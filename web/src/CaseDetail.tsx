import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Check, CircleDollarSign, ReceiptText, ShieldCheck, X } from "lucide-react";
import { useState } from "react";
import { ApiError } from "./api";
import type { Case, Decision, OperatorApi } from "./api";
import { ErrorNotice, formatCode, formatDate, formatMoney, intentLabels, StatusPill } from "./ui";

export function CaseDetail({ item, api, onChanged }: { item: Case; api: OperatorApi; onChanged: (item: Case) => void }) {
  const [note, setNote] = useState("");
  const queryClient = useQueryClient();
  const approval = item.approval;
  const decision = useMutation({
    mutationFn: (action: Decision) => api.decide(item.id, approval!.id, action, note.trim() || null),
    onSuccess: onChanged,
    onError: (error) => {
      if (error instanceof ApiError && (error.status === 409 || error.status === 404)) {
        for (const queryKey of [["case", item.id], ["queue"], ["trace", item.id], ["metrics"]]) {
          void queryClient.invalidateQueries({ queryKey });
        }
      }
    },
  });
  return (
    <>
      <div className="case-heading">
        <div>
          <p className="case-kicker">{intentLabels[item.intent]}</p>
          <h2>{item.order_ref ?? "No order reference"}</h2>
        </div>
        <StatusPill status={item.status} />
      </div>
      <div className="case-content">
        <dl className="case-meta">
          <div><dt>Customer</dt><dd className="mono">{item.customer_ref}</dd></div>
          <div><dt>Submitted</dt><dd><time dateTime={item.created_at}>{formatDate(item.created_at)}</time></dd></div>
          <div className="full-width"><dt>Case ID</dt><dd className="mono">{item.id}</dd></div>
          {item.resolution_code &&
            <div className="full-width"><dt>Resolution</dt><dd className="sentence">{formatCode(item.resolution_code)}</dd></div>}
        </dl>
        <section className="case-section" aria-labelledby="message-heading">
          <h3 id="message-heading">Customer request</h3>
          <p className="case-message">{item.message}</p>
          {item.reply && <><h3>Agent reply</h3><p className="case-message">{item.reply}</p></>}
        </section>
        {approval && (
          <section className={`case-section approval-box ${approval.status}`} aria-labelledby="approval-heading">
            <div className="sub-heading">
              <ShieldCheck size={17} aria-hidden="true" /><h3 id="approval-heading">Refund approval</h3>
              <span className="amount">{formatMoney(approval.amount_cents)}</span>
            </div>
            {approval.status === "pending" && item.status === "awaiting_approval" ? (
              <div className="review-form">
                <label htmlFor="review-note">Decision note <span>(optional)</span></label>
                <textarea id="review-note" rows={2} maxLength={1000} value={note}
                  onChange={(event) => setNote(event.target.value)} disabled={decision.isPending} placeholder="Add context for the audit trail" />
                <div className="review-actions">
                  <button type="button" className="button primary" disabled={decision.isPending}
                    onClick={() => decision.mutate("approve")}><Check size={16} aria-hidden="true" />Approve refund</button>
                  <button type="button" className="button deny" disabled={decision.isPending}
                    onClick={() => decision.mutate("deny")}><X size={16} aria-hidden="true" />Deny refund</button>
                </div>
                {decision.isPending && <p className="muted" role="status">Saving decision…</p>}
              </div>
            ) : (
              <div className="decision-result">
                <p>{approval.status === "approved" ? "Approved" : approval.status === "denied" ? "Denied" : "Pending"}
                  {approval.decided_by && <> by <span className="mono">{approval.decided_by}</span></>}
                </p>
                {approval.decision_note && <p className="muted">{approval.decision_note}</p>}
              </div>
            )}
          </section>
        )}
        {decision.error && <ErrorNotice error={decision.error} />}
        <section className="case-section ledger" aria-labelledby="ledger-heading">
          <div className="sub-heading">
            <ReceiptText size={17} aria-hidden="true" /><h3 id="ledger-heading">Refund ledger</h3>
          </div>
          {item.refund ? (
            <div className="receipt">
              <CircleDollarSign size={19} aria-hidden="true" />
              <div>
                <p><strong>{formatMoney(item.refund.amount_cents)}</strong> recorded</p>
                <p className="mono refund-id">{item.refund.id}</p>
                <time className="muted" dateTime={item.refund.created_at}>{formatDate(item.refund.created_at)}</time>
              </div>
            </div>
          ) : <p className="muted">No refund recorded.</p>}
        </section>
      </div>
    </>
  );
}
