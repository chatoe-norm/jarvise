/** Partner Admin tab. Ledger writes are confirmed in Telegram, not in the browser. */
export const ADMIN_POLL_MS = 30_000;
/** Overview runs a fresh Binance transfer audit per read; poll it less often. */
export const ADMIN_OVERVIEW_POLL_MS = 300_000;

export const ADMIN_TAB_IDS = [
  "overview",
  "accounts",
  "due",
  "closed",
  "kyc",
  "verify",
  "commands",
  "settings",
] as const;

export type AdminTabId = (typeof ADMIN_TAB_IDS)[number];

export function adminPollMs(tab: AdminTabId): number {
  return tab === "overview" ? ADMIN_OVERVIEW_POLL_MS : ADMIN_POLL_MS;
}

/** Coming back to the browser tab does not re-run the overview audit within this window. */
export const ADMIN_OVERVIEW_VISIBLE_MIN_MS = 60_000;

export function refreshOnVisible(tab: AdminTabId, lastOverviewMs: number | null, nowMs: number): boolean {
  if (tab !== "overview" || lastOverviewMs == null) return true;
  return nowMs - lastOverviewMs >= ADMIN_OVERVIEW_VISIBLE_MIN_MS;
}

/**
 * Only the newest refresh for the tab on screen may write page state.
 * A refresh asked for a tab that is no longer on screen is refused up front, so it cannot
 * invalidate the current tab's request (or leave the page stuck loading).
 */
export class RefreshGate {
  private seq = 0;

  begin(active: AdminTabId, onScreen: AdminTabId): number | null {
    if (active !== onScreen) return null;
    this.seq += 1;
    return this.seq;
  }

  isCurrent(token: number, active: AdminTabId, onScreen: AdminTabId): boolean {
    return token === this.seq && active === onScreen;
  }
}

export const ADMIN_TABS: { id: AdminTabId; label: string }[] = [
  { id: "overview", label: "ภาพรวม" },
  { id: "accounts", label: "บัญชีเว็บ" },
  { id: "due", label: "ค้างจ่าย" },
  { id: "closed", label: "ปิดแล้ว" },
  { id: "kyc", label: "KYC" },
  { id: "verify", label: "ตรวจสมุด" },
  { id: "commands", label: "คำสั่งจากเว็บ" },
  { id: "settings", label: "ตั้งค่า" },
];

const SECTION_LABEL: Record<string, string> = {
  due: "ค้างจ่าย",
  awaiting: "รอบันทึกเงินบาท",
  carry: "ยกยอดหลังปิด",
  pending: "รายการค้าง",
};

const VERIFY_LABEL: Record<string, string> = {
  units_fold: "หน่วยไม่พับตรง",
  status: "สถานะไม่ตรง",
  request_event: "คำขอกับรายการไม่ตรง",
  payout_state: "สถานะการจ่ายไม่ตรง",
  payout_amount: "จำนวนจ่ายไม่ตรง",
  I2: "โซ่หน่วยรวม",
  I3: "NAV ของเจ้าของ",
  I5: "ยอดติดลบ",
  I6: "แอดมินเท่านั้น",
  ledger: "สมุดไม่ตรง",
};

const STATE_MARK: Record<string, string> = {
  up: "🟢",
  down: "🔴",
};

export type AdminPartnerRow = {
  id: string;
  name: string;
  state: string | null;
  bound: boolean;
  joined_ms: number | null;
  units: string | null;
  cost: string | null;
  share: string;
  value: string | null;
  profit: string | null;
  fee_if_closed: string | null;
  fee_bps?: number;
  fee_source?: "default" | "override" | "admin";
};

export type AdminPartnerSettings = {
  settings: {
    fee_default_bps: number;
    min_convert_share_usdt: string;
    min_withdraw_cash_usdt: string;
    min_deposit_usdt: string;
    close_min_days: number;
    request_ttl_hours: number;
    invite_ttl_hours: number;
    max_deposit_thb: string;
    fx_spread_bps: number;
  };
  log: {
    id: number;
    key: string;
    partner_id: string | null;
    partner_name: string | null;
    old_value: string | null;
    new_value: string | null;
    source: string;
    at_ms: number;
  }[];
};

export function feeShareLabel(bps: number | undefined, source: string | undefined): string {
  if (bps == null || !Number.isFinite(bps)) return "—";
  const text = (bps / 100).toFixed(2).replace(/0+$/, "").replace(/\.$/, "");
  if (source === "override") return `${text}% (กำหนดเอง)`;
  if (source === "admin") return `${text}%`;
  return `${text}% (ค่าเริ่มต้น)`;
}

export type AdminOverview = {
  initialized: boolean;
  account_ok: boolean;
  error_code: string | null;
  error_text: string | null;
  warning_text: string | null;
  as_of_ms: number;
  stamp: string;
  read_at_ms: number | null;
  value: string | null;
  wallet: string | null;
  unrealized: string | null;
  open_positions: number | null;
  due: string | null;
  units: string | null;
  nav: string | null;
  nav_error: string | null;
  show_valuation: boolean;
  unrecorded_status: string | null;
  unrecorded_count: number;
  awaiting_thb: number;
  closed_count: number;
  pending_count: number;
  verify_ok: boolean;
  verify_mismatch_count: number;
  partners: AdminPartnerRow[];
};

export type AdminDueRow = {
  section: string;
  name: string;
  kind: string;
  kind_label: string;
  amount: string | null;
  age_ms: number | null;
  expires_at_ms: number | null;
  request_id?: string;
};

export type AdminClosedRow = {
  id: string;
  name: string;
  closed_at_ms: number | null;
  cash: string | null;
  status: string;
};

export type AdminKycRow = {
  name: string;
  is_admin: boolean;
  state: string;
  label: string;
  bank_code: string | null;
  account_last4: string | null;
  holder_matches: boolean | null;
  real_name_mask: string | null;
  holder_name_mask: string | null;
};

export type AdminVerify = {
  ok: boolean;
  codes: string[];
};

export function defaultAdminTab(hash: string): AdminTabId {
  const id = hash.replace(/^#/, "").toLowerCase();
  if ((ADMIN_TAB_IDS as readonly string[]).includes(id)) return id as AdminTabId;
  return "overview";
}

function splitDecimal(raw: string): { neg: boolean; whole: string; frac: string } | null {
  const text = raw.trim();
  const neg = text.startsWith("-");
  const body = neg ? text.slice(1) : text;
  if (!/^\d+(\.\d+)?$/.test(body)) return null;
  const [whole, frac = ""] = body.split(".");
  return { neg, whole: whole ?? "0", frac };
}

function groupThousands(whole: string): string {
  return whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/** Floor to cents, same as Python ``fmt_usdt``. A zero result is ``0.00``. */
export function fmtUsdt(raw: string | null | undefined): string {
  if (raw == null || raw.trim() === "") return "—";
  const parts = splitDecimal(raw);
  if (!parts) return "—";
  const cents = (parts.frac + "00").slice(0, 2);
  if (parts.whole === "0" && cents === "00") return "0.00";
  const shown = `${groupThousands(parts.whole)}.${cents}`;
  return parts.neg ? `-${shown}` : shown;
}

/** Floor to 6 decimal places, no thousands separator. Same as ``fmt_nav``. */
export function fmtNav(raw: string | null | undefined): string {
  if (raw == null || raw.trim() === "") return "—";
  const parts = splitDecimal(raw);
  if (!parts) return "—";
  const frac = (parts.frac + "000000").slice(0, 6);
  const shown = `${parts.whole}.${frac}`;
  return parts.neg ? `-${shown}` : shown;
}

/** Floor to 4 decimal places with thousands separators. Same as ``fmt_units``. */
export function fmtUnits(raw: string | null | undefined): string {
  if (raw == null || raw.trim() === "") return "—";
  const parts = splitDecimal(raw);
  if (!parts) return "—";
  const frac = (parts.frac + "0000").slice(0, 4);
  const shown = `${groupThousands(parts.whole)}.${frac}`;
  return parts.neg ? `-${shown}` : shown;
}

export function fmtBangkok(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms <= 0) return "—";
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Bangkok",
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).formatToParts(new Date(ms));
  const get = (type: Intl.DateTimeFormatPartTypes) => parts.find((part) => part.type === type)?.value ?? "";
  return `${get("day")}/${get("month")}/${get("year")} ${get("hour")}:${get("minute")}`;
}

export function fmtAge(ms: number | null): string {
  if (ms == null || !Number.isFinite(ms)) return "—";
  const min = Math.floor(ms / 60_000);
  if (min < 60) return `${min} นาที`;
  const hours = Math.floor(min / 60);
  if (hours < 48) return `${hours} ชม.`;
  return `${Math.floor(hours / 24)} วัน`;
}

export function accountBanner(data: AdminOverview): string | null {
  if (!data.account_ok) return data.error_text || "อ่านมูลค่าพอร์ตไม่ได้";
  return null;
}

export function warningBanner(data: AdminOverview): string | null {
  return data.warning_text;
}

export function partnerMoney(raw: string | null, show: boolean): string {
  if (!show || raw == null) return "—";
  return fmtUsdt(raw);
}

export function stateMark(state: string | null): string {
  if (!state) return "⚪";
  return STATE_MARK[state] ?? "⚪";
}

export function sectionLabel(section: string): string {
  return SECTION_LABEL[section] ?? section;
}

export function verifyLabel(code: string): string {
  return VERIFY_LABEL[code] ?? code;
}

export const GATED_COMMANDS = ["add", "cost", "invite", "unbind"] as const;

export type AdminCommandBody =
  | { cmd: "init" }
  | { cmd: "add"; name: string }
  | { cmd: "dep"; name: string; amount: string }
  | { cmd: "cost"; name: string; new_cost: string; reason: string }
  | { cmd: "invite" | "unbind" | "cv" | "wd" | "close"; name: string }
  | { cmd: "owner"; side: "dep" | "wd"; amount: string; tran_id?: string }
  | {
      cmd: "paid";
      target: string;
      sold: string;
      rate: string;
      trade: string;
      net: string;
      chain?: string;
      wd?: string;
      bank?: string;
      slip?: string;
      sale?: string;
      note?: string;
    }
  | {
      cmd: "fix";
      target: string;
      reason: string;
      sold?: string;
      rate?: string;
      trade?: string;
      net?: string;
      chain?: string;
      wd?: string;
      bank?: string;
      slip?: string;
      sale?: string;
    }
  | { cmd: "carry"; name: string; amount: string; rate: string; reason: string }
  | { cmd: "fee"; mode: "default"; percent: string }
  | { cmd: "fee"; mode: "partner"; name: string; percent: string }
  | {
      cmd: "limits";
      kind: "convert" | "withdraw" | "deposit" | "close" | "request" | "invite" | "maxthb" | "spread";
      value: string;
    };

export type AdminCommandResult = {
  ok: boolean;
  status?: string;
  expires_at_ms?: number;
  reason?: string;
  message_th?: string;
};

export type AdminWebCommand = {
  id: number;
  cmd: string;
  partner_name: string | null;
  status: string;
  reason: string | null;
  created_ms: number;
  expires_ms: number;
  decided_ms: number | null;
};

const COMMAND_STATUS: Record<string, string> = {
  pending: "รอการกดใน Telegram",
  confirmed: "ยืนยันแล้ว",
  cancelled: "ยกเลิก",
  expired: "หมดอายุ",
  dispatched: "ส่งไป Telegram แล้ว",
  failed: "ไม่สำเร็จ",
};

export function adminPostHeaders(): Record<string, string> {
  return { "Content-Type": "application/json", "X-Jarvise-Admin": "1" };
}

export function showInitAction(initialized: boolean): boolean {
  return !initialized;
}

export function countdownLabel(expiresAtMs: number, nowMs: number): string {
  const left = Math.max(0, expiresAtMs - nowMs);
  const total = Math.ceil(left / 1000);
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
}

export function commandStatusLabel(status: string): string {
  return COMMAND_STATUS[status] ?? status;
}

export function isGatedCommand(cmd: string): boolean {
  return (GATED_COMMANDS as readonly string[]).includes(cmd);
}

/** Drop blank optional keys so the server builds the same `p` line as Telegram. */
export function buildCommand(body: AdminCommandBody): AdminCommandBody {
  if (body.cmd === "paid" || body.cmd === "fix") {
    const next: Record<string, string> = { cmd: body.cmd };
    for (const [key, value] of Object.entries(body)) {
      if (key === "cmd") continue;
      if (typeof value === "string" && value.trim() !== "") next[key] = value.trim();
    }
    return next as AdminCommandBody;
  }
  if (body.cmd === "owner") {
    const tran = body.tran_id?.trim();
    return tran ? { ...body, tran_id: tran } : { cmd: "owner", side: body.side, amount: body.amount.trim() };
  }
  return body;
}

