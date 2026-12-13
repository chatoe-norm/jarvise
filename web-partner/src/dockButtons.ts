/** Pure dock label and lock choice. The React screen applies the click. */

export const LOCK_TOAST_FALLBACK = "ตอนนี้ทำรายการนี้ไม่ได้";

export type DockButtonInput = {
  text: string;
  action: string;
  code?: "cv" | "wd" | "cl";
  display_text?: string;
  locked?: boolean;
  lock_toast?: string | null;
};

export type DockButtonState = {
  /** NAV buttons use `code` only, so focus stays when pp:lk flips to pp:rq. */
  key: string;
  text: string;
  locked: boolean;
  /**
   * Thai message when locked. Always set in that case (server toast, or
   * LOCK_TOAST_FALLBACK). Null only when unlocked. The screen shows this
   * immediately and must not call `action` or any API while locked.
   */
  lockToast: string | null;
  action: string;
};

export function dockButtonState(btn: DockButtonInput): DockButtonState {
  const locked = btn.locked === true;
  const raw = btn.lock_toast;
  const toast = typeof raw === "string" && raw.length > 0 ? raw : LOCK_TOAST_FALLBACK;
  return {
    key: btn.code ?? btn.action + btn.text,
    text: btn.display_text ?? btn.text,
    locked,
    lockToast: locked ? toast : null,
    action: btn.action,
  };
}
