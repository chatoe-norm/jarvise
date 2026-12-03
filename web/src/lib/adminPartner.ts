/** Read-only partner Admin tab. Poll matches the dashboard interval. */
export const ADMIN_POLL_MS = 30_000;

export const ADMIN_TAB_IDS = ["overview", "due", "closed", "kyc", "verify"] as const;

export type AdminTabId = (typeof ADMIN_TAB_IDS)[number];

export const ADMIN_TABS: { id: AdminTabId; label: string }[] = [
  { id: "overview", label: "ภาพรวม" },
  { id: "due", label: "ค้างจ่าย" },
  { id: "closed", label: "ปิดแล้ว" },
  { id: "kyc", label: "KYC" },
  { id: "verify", label: "ตรวจสมุด" },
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
};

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
