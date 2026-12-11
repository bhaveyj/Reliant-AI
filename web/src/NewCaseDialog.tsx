import { useMutation } from "@tanstack/react-query";
import { Plus, Send, X } from "lucide-react";
import { useEffect, useRef } from "react";
import type { FormEvent } from "react";
import type { Case, Intent, OperatorApi, Submission } from "./api";
import { ErrorNotice } from "./ui";

const referencePattern = "[A-Za-z0-9._\\x2D]{1,64}";

export function NewCaseDialog({ open, close, api, onCreated }: {
  open: boolean;
  close: () => void;
  api: OperatorApi;
  onCreated: (item: Case) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const form = useRef<HTMLFormElement>(null);
  const submission = useRef<{ payload: string; key: string } | null>(null);
  const create = useMutation({
    mutationFn: ({ body, key }: { body: Submission; key: string }) => api.create(body, key),
    onSuccess: (item) => {
      submission.current = null;
      form.current?.reset();
      onCreated(item);
    },
  });
  useEffect(() => {
    const element = dialog.current;
    if (open && !element?.open) element?.showModal();
    if (!open && element?.open) element.close();
  }, [open]);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (create.isPending) return;
    const fields = new FormData(event.currentTarget);
    const body: Submission = {
      customer_ref: String(fields.get("customer_ref")).trim(),
      order_ref: String(fields.get("order_ref")).trim() || null,
      intent: fields.get("intent") as Intent,
      message: String(fields.get("message")).trim(),
    };
    const payload = JSON.stringify(body);
    if (submission.current?.payload !== payload) submission.current = { payload, key: crypto.randomUUID() };
    create.mutate({ body, key: submission.current.key });
  }

  return (
    <dialog ref={dialog} aria-labelledby="intake-heading" onCancel={(event) => {
      event.preventDefault();
      if (!create.isPending) close();
    }}>
      <form ref={form} onSubmit={submit}>
        <div className="dialog-heading">
          <span className="dialog-icon"><Plus size={22} aria-hidden="true" /></span>
          <h2 id="intake-heading">Submit a case</h2>
          <button className="button icon-button" type="button" onClick={close} disabled={create.isPending}
            aria-label="Close case submission"><X size={20} aria-hidden="true" /></button>
        </div>
        <fieldset disabled={create.isPending}>
          <div className="field-row">
            <label>Customer reference<input name="customer_ref" required maxLength={64} pattern={referencePattern} placeholder="customer-101" /></label>
            <label>Order reference <span>(optional)</span><input name="order_ref" maxLength={64} pattern={referencePattern} placeholder="order-204" /></label>
          </div>
          <label>Case intent
            <select name="intent" defaultValue="refund_request">
              <option value="refund_request">Refund request</option>
              <option value="order_inquiry">Order inquiry</option>
            </select>
          </label>
          <label>Customer message
            <textarea name="message" required rows={4} maxLength={4000} placeholder="Describe the customer’s request"
              onInput={(event) => {
                const field = event.currentTarget;
                field.setCustomValidity(field.value && !field.value.trim() ? "Enter a customer message." : "");
              }} />
          </label>
        </fieldset>
        {create.error && <ErrorNotice error={create.error} />}
        <div className="dialog-actions">
          <button className="button secondary" type="button" onClick={close} disabled={create.isPending}>Cancel</button>
          <button className="button primary" disabled={create.isPending}>
            <Send size={16} aria-hidden="true" />{create.isPending ? "Submitting…" : "Submit case"}
          </button>
        </div>
      </form>
    </dialog>
  );
}
