/** Self-set usernames. The server applies the same rule and is authoritative. */

export const USERNAME_ASCII_RE = /^[A-Za-z0-9]+$/;

export const USERNAME_INVALID_CHARS_TH =
  "ใช้ได้เฉพาะตัวอักษรภาษาอังกฤษ (A-Z, a-z) และตัวเลข (0-9) เท่านั้น";

export function usernameCharsetOk(raw: string): boolean {
  return USERNAME_ASCII_RE.test(raw.trim());
}

export function usernameHint(minLen: number, maxLen: number): string {
  return `ภาษาอังกฤษและตัวเลขเท่านั้น ${minLen}–${maxLen} ตัว`;
}
