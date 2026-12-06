import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { CONFIRM_EXPIRED_TEXT, confirmExpiry, confirmWordMatches } from "@/lib/killConfirm";
import { ownerReasonReady } from "@/lib/ownerReview";

export type ConfirmOptions = {
  title: string;
  body?: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  /** danger = red confirm button for actions that halt, cancel or reset things. */
  tone?: "danger" | "default";
  /** When set, confirm stays disabled until the textarea has 10+ characters. */
  reasonLabel?: string;
  /** When set, confirm stays disabled until the input equals this word exactly. */
  typedWord?: string;
  typedWordLabel?: string;
  /** Shown read-only. Does not gate the button. */
  readonlyReason?: string;
  /** Local deadline. Confirm disables after this instant. */
  expiresAtMs?: number;
};

type ConfirmResult = boolean | string;
type Pending = { opts: ConfirmOptions; resolve: (ok: ConfirmResult) => void };

/**
 * Promise-based confirm for owner actions that change state (kill switch, job runs, resets).
 * Render `dialog` once in the component; `await confirm({...})` resolves true only on confirm.
 */
export function useConfirm() {
  const [pending, setPending] = useState<Pending | null>(null);

  const confirm = useCallback(
    (opts: ConfirmOptions) =>
      new Promise<ConfirmResult>((resolve) => {
        setPending({ opts, resolve });
      }),
    [],
  );

  const settle = useCallback(
    (ok: ConfirmResult) => {
      pending?.resolve(ok);
      setPending(null);
    },
    [pending],
  );

  const dialog = pending ? <ConfirmDialog opts={pending.opts} onSettle={settle} /> : null;
  return { confirm, dialog };
}

function ConfirmDialog({ opts, onSettle }: { opts: ConfirmOptions; onSettle: (ok: ConfirmResult) => void }) {
  const cancelRef = useRef<HTMLButtonElement>(null);
  const [reason, setReason] = useState("");
  const [typed, setTyped] = useState("");
  const [nowMs, setNowMs] = useState(() => Date.now());
  const needsReason = Boolean(opts.reasonLabel);
  const reasonOk = !needsReason || ownerReasonReady(reason);
  const needsWord = Boolean(opts.typedWord);
  const wordOk = !needsWord || confirmWordMatches(typed, opts.typedWord ?? "");
  const expiry = opts.expiresAtMs == null ? null : confirmExpiry(opts.expiresAtMs, nowMs);
  const expired = expiry?.expired === true;
  const canConfirm = reasonOk && wordOk && !expired;

  useEffect(() => {
    // Focus Cancel, not Confirm or the word input: a stray Enter must not run the action.
    cancelRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onSettle(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onSettle]);

  useEffect(() => {
    if (opts.expiresAtMs == null) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 500);
    return () => window.clearInterval(timer);
  }, [opts.expiresAtMs]);

  return (
    <div
      className="fixed inset-0 z-[70] flex items-end bg-black/70 backdrop-blur-sm sm:items-center sm:justify-center sm:p-4"
      onClick={() => onSettle(false)}
    >
      <div
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="confirm-dialog-title"
        className="w-full rounded-t-2xl border border-[var(--color-border)] bg-[var(--color-card)] p-5 shadow-2xl sm:max-w-md sm:rounded-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id="confirm-dialog-title" className="text-base font-semibold text-[var(--color-foreground)]">
          {opts.title}
        </h2>
        {opts.body ? <div className="mt-2 text-sm text-[var(--color-muted)]">{opts.body}</div> : null}
        {opts.readonlyReason ? (
          <div className="mt-3 text-sm text-[var(--color-foreground)]">
            เหตุผลที่ปลดล็อก
            <p className="mt-1 whitespace-pre-wrap rounded-md border border-[var(--color-border)] px-3 py-2 text-sm">
              {opts.readonlyReason}
            </p>
          </div>
        ) : null}
        {needsReason ? (
          <label className="mt-3 block text-sm text-[var(--color-foreground)]">
            {opts.reasonLabel}
            <textarea
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              className="mt-1 min-h-24 w-full rounded-md border border-[var(--color-border)] bg-transparent px-3 py-2 text-sm"
            />
          </label>
        ) : null}
        {needsWord ? (
          <label className="mt-3 block text-sm text-[var(--color-foreground)]">
            {opts.typedWordLabel ?? `พิมพ์ ${opts.typedWord} เพื่อยืนยัน`}
            <input
              value={typed}
              onChange={(event) => setTyped(event.target.value)}
              disabled={expired}
              autoComplete="off"
              autoCorrect="off"
              spellCheck={false}
              className="mt-1 w-full rounded-md border border-[var(--color-border)] bg-transparent px-3 py-2 text-sm"
            />
          </label>
        ) : null}
        {expiry ? (
          <p className="mt-2 text-sm text-[var(--color-muted)]" role="status">
            {expired ? CONFIRM_EXPIRED_TEXT : `เหลือ ${expiry.remainingSec} วินาที`}
          </p>
        ) : null}
        <div className="mt-5 flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <Button ref={cancelRef} type="button" variant="outline" className="h-11 sm:h-9 pointer-coarse:min-h-11 pointer-coarse:min-w-11" onClick={() => onSettle(false)}>
            {opts.cancelLabel ?? "ยกเลิก"}
          </Button>
          <Button
            type="button"
            variant={opts.tone === "danger" ? "danger" : "default"}
            className="h-11 sm:h-9 pointer-coarse:min-h-11 pointer-coarse:min-w-11"
            disabled={!canConfirm}
            onClick={() => onSettle(needsReason ? reason.trim() : true)}
          >
            {opts.confirmLabel ?? "ยืนยัน"}
          </Button>
        </div>
      </div>
    </div>
  );
}
