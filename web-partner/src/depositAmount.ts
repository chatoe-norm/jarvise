/** Canonical THB deposit amount, matching the server rules in partner_portal_api._canonical_thb. */

export const MAX_DEPOSIT_THB_DEFAULT = 10_000_000;

export type ThbCheck =
  | { ok: true; satang: number; thb: number; text: string }
  | { ok: false; reason: "empty" | "bad_amount" | "bad_amount_precision" | "above_max_deposit" };

/**
 * Parse what the partner typed. At most 2 decimals, > 0 and <= maxThb.
 * The QR, the USDT preview and the POST all use the returned value, so the
 * amount the partner pays is the amount the server records.
 */
export function canonicalThb(raw: string, maxThb: number = MAX_DEPOSIT_THB_DEFAULT): ThbCheck {
  const s = String(raw ?? "").replace(/,/g, "").trim();
  if (s === "") return { ok: false, reason: "empty" };
  const m = /^(\d+)(?:\.(\d*))?$/.exec(s);
  if (!m) return { ok: false, reason: "bad_amount" };
  const whole = m[1].replace(/^0+(?=\d)/, "");
  const frac = m[2] ?? "";
  if (frac.replace(/0+$/, "").length > 2) return { ok: false, reason: "bad_amount_precision" };
  if (whole.length > 12) return { ok: false, reason: "above_max_deposit" };
  const satang = Number(whole) * 100 + Number((frac + "00").slice(0, 2));
  if (!Number.isSafeInteger(satang) || satang <= 0) return { ok: false, reason: "bad_amount" };
  if (satang > Math.round(maxThb * 100)) return { ok: false, reason: "above_max_deposit" };
  const thb = satang / 100;
  const text = `${Math.floor(satang / 100)}.${String(satang % 100).padStart(2, "0")}`;
  return { ok: true, satang, thb, text };
}
