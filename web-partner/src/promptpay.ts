/** Thai PromptPay EMV QR (phone) with optional amount. */

import { encode } from "uqr";

export const PROMPTPAY_PHONE = "0992691116";
export const PROMPTPAY_PHONE_DISPLAY = "099-269-1116";

function tlv(id: string, value: string): string {
  const len = value.length.toString().padStart(2, "0");
  return `${id}${len}${value}`;
}

function crc16ccitt(payload: string): string {
  let crc = 0xffff;
  for (let i = 0; i < payload.length; i += 1) {
    crc ^= payload.charCodeAt(i) << 8;
    for (let b = 0; b < 8; b += 1) {
      if (crc & 0x8000) crc = ((crc << 1) ^ 0x1021) & 0xffff;
      else crc = (crc << 1) & 0xffff;
    }
  }
  return crc.toString(16).toUpperCase().padStart(4, "0");
}

/** Mobile → PromptPay merchant id: drop leading 0, prefix 0066. */
export function promptpayMerchantId(phone: string = PROMPTPAY_PHONE): string {
  const digits = phone.replace(/\D/g, "");
  const national = digits.startsWith("0") ? digits.slice(1) : digits;
  return `0066${national}`;
}

export function buildPromptPayPayload(amountThb: number | null, phone: string = PROMPTPAY_PHONE): string {
  const merchant = tlv("00", "A000000677010111") + tlv("01", promptpayMerchantId(phone));
  const hasAmount = amountThb != null && Number.isFinite(amountThb) && amountThb > 0;
  const amount = hasAmount ? amountThb.toFixed(2) : null;
  let body =
    tlv("00", "01") +
    tlv("01", hasAmount ? "12" : "11") +
    tlv("29", merchant) +
    tlv("53", "764") +
    tlv("58", "TH");
  if (amount) body += tlv("54", amount);
  const withCrcTag = `${body}6304`;
  return withCrcTag + crc16ccitt(withCrcTag);
}

export function promptpayQrSvg(amountThb: number | null, phone: string = PROMPTPAY_PHONE): string {
  const payload = buildPromptPayPayload(amountThb, phone);
  const { data, size } = encode(payload, { ecc: "M", border: 2 });
  const cell = 4;
  const dim = size * cell;
  const rects: string[] = [];
  for (let y = 0; y < size; y += 1) {
    for (let x = 0; x < size; x += 1) {
      if (data[y]?.[x]) {
        rects.push(`<rect x="${x * cell}" y="${y * cell}" width="${cell}" height="${cell}" />`);
      }
    }
  }
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${dim}" height="${dim}" viewBox="0 0 ${dim} ${dim}" role="img" aria-label="PromptPay QR"><rect width="100%" height="100%" fill="#fff"/>${rects.join("")}</svg>`;
}
