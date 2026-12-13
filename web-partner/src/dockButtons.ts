/** Pure dock label and lock choice. The React screen applies the click. */

export type DockButtonInput = {
  text: string;
  action: string;
  code?: "cv" | "wd" | "cl";
  display_text?: string;
  locked?: boolean;
  lock_toast?: string | null;
};

export type DockButtonState = {
  key: string;
  text: string;
  locked: boolean;
  /**
   * Thai toast to show. A non-null value means do not call the API.
   * Null means use the existing action handler (including a locked button
   * whose toast is missing).
   */
  lockToast: string | null;
  action: string;
};

export function dockButtonState(btn: DockButtonInput): DockButtonState {
  const locked = btn.locked === true;
  const raw = btn.lock_toast;
  const lockToast = locked && typeof raw === "string" && raw.length > 0 ? raw : null;
  return {
    key: btn.action + (btn.code ?? btn.text),
    text: btn.display_text ?? btn.text,
    locked,
    lockToast,
    action: btn.action,
  };
}
