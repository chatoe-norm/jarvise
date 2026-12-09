/** Pure helpers for the /ops kill-switch second confirm. */

import { errorMessage } from "@/lib/errors";

export type KillSwitchCurrent = {
  engaged: boolean;
  known: boolean;
  reason?: string | null;
};

export type KillSwitchPrepare = {
  ok: boolean;
  token: string;
  action: "on" | "off";
  ttl_sec: number;
  expires_at_ms: number;
  current: KillSwitchCurrent;
  confirm_word: string;
};

export type KillStep2Input = {
  action: "on" | "off";
  current: KillSwitchCurrent;
  confirm_word: string;
};

export type KillStep2 = {
  title: string;
  lines: string[];
  confirmLabel: string;
  tone: "danger" | "default";
  typedWord: string | null;
  typedWordLabel: string | null;
  readonlyReason: string | null;
};

export const CONFIRM_EXPIRED_TEXT = "หมดเวลา — กดปุ่มใหม่อีกครั้ง";
export const KILL_CONFIRM_FAILED_TEXT = "ยืนยันไม่สำเร็จ — กดปุ่ม Kill-Switch แล้วเริ่มใหม่";

/** Fallback when the server omits `detail`. Keep in step with kill_confirm.CONFIRM_DETAIL. */
export const KILL_ERROR_TEXT: Record<string, string> = {
  confirm_token_required: "ต้องมีรหัสยืนยันจากปุ่ม Kill-Switch — กดปุ่มแล้วเริ่มใหม่",
  confirm_token_invalid: "รหัสยืนยันใช้ไม่ได้ — กดปุ่ม Kill-Switch แล้วเริ่มใหม่",
  confirm_token_expired: "หมดเวลา — กดปุ่ม Kill-Switch แล้วเริ่มใหม่",
  confirm_token_invalid_or_expired: "รหัสยืนยันใช้ไม่ได้หรือหมดเวลา — กดปุ่ม Kill-Switch แล้วเริ่มใหม่",
  confirm_token_wrong_action: "รหัสนี้สำหรับคนละคำสั่ง — กดปุ่ม Kill-Switch แล้วเริ่มใหม่",
  confirm_token_wrong_user: "รหัสนี้ไม่ตรงกับผู้ใช้ที่กดปุ่ม — กดปุ่ม Kill-Switch แล้วเริ่มใหม่",
  confirm_state_changed: "สถานะ Kill-Switch เปลี่ยนไปแล้ว — กดปุ่มแล้วเริ่มใหม่",
  confirm_action_invalid: "คำสั่ง Kill-Switch ไม่ถูกต้อง — กดปุ่ม Kill-Switch แล้วเริ่มใหม่",
  kill_confirm_unavailable:
    "ยืนยันไม่ได้ตอนนี้ เพราะอ่านหรือเก็บสถานะไม่สำเร็จ — Kill-Switch ไม่ถูกเปลี่ยน",
};

export function confirmWordMatches(typed: string, word: string): boolean {
  return typed === word;
}

export function currentStateLine(current: KillSwitchCurrent): string {
  if (current.known === false) return "ตอนนี้: ไม่ทราบสถานะ";
  if (current.engaged) {
    const reason = (current.reason ?? "").trim();
    return reason ? `Kill-Switch ทำงานอยู่ (${reason})` : "Kill-Switch ทำงานอยู่";
  }
  return "Kill-Switch ไม่ทำงานอยู่";
}

export function killStep2(prep: KillStep2Input, ownerReason: string | null): KillStep2 {
  const stateLine = currentStateLine(prep.current);
  if (prep.action === "on") {
    return {
      title: "ยืนยันอีกครั้ง: เปิด Kill-Switch",
      lines: ["คำสั่ง: เปิด Kill-Switch", stateLine],
      confirmLabel: "ยืนยันอีกครั้ง",
      tone: "danger",
      typedWord: prep.confirm_word,
      typedWordLabel: `พิมพ์ ${prep.confirm_word} เพื่อยืนยัน`,
      readonlyReason: null,
    };
  }
  return {
    title: "ยืนยันอีกครั้ง: ปลด Kill-Switch",
    lines: ["คำสั่ง: ปลด Kill-Switch", stateLine],
    confirmLabel: "ยืนยันอีกครั้ง",
    tone: "default",
    typedWord: null,
    typedWordLabel: null,
    readonlyReason: ownerReason,
  };
}

/** Server TTL, started when the prepare response arrives on this browser. */
export function confirmExpiresAtMs(ttlSec: number, nowMs: number): number {
  return nowMs + ttlSec * 1000;
}

export function confirmExpiry(
  expiresAtMs: number,
  nowMs: number,
): { expired: boolean; remainingSec: number } {
  const remainingMs = expiresAtMs - nowMs;
  if (!(remainingMs > 0)) return { expired: true, remainingSec: 0 };
  return { expired: false, remainingSec: Math.ceil(remainingMs / 1000) };
}

export function killErrorText(code: string): string | null {
  return KILL_ERROR_TEXT[code] ?? null;
}

/** Prefer the server Thai `detail`, then a known code, then any other error string. */
export function killRefusalMessage(data: unknown, raw: string, status: number): string {
  if (data && typeof data === "object" && !Array.isArray(data)) {
    const record = data as { detail?: unknown; error?: unknown };
    if (typeof record.detail === "string" && record.detail.trim()) return record.detail;
    if (typeof record.error === "string" && record.error.trim()) {
      return killErrorText(record.error) ?? record.error;
    }
  }
  return errorMessage(raw, status);
}
