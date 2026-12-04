/** Confirm-dialog body for an approval. Action is matched case-insensitively. */
export function approveConfirmBody(
  action: string | null | undefined,
  liveTrading: boolean,
): string {
  const flat = String(action ?? "").toLowerCase() === "flat";
  const live = liveTrading === true;
  if (flat && live) return "ระบบจะส่งคำสั่งปิดไม้จริงตามการ์ดนี้";
  if (flat) return "ระบบจะจำลองการปิดไม้ตามการ์ดนี้";
  if (live) return "ระบบจะส่งคำสั่งเปิดไม้จริงตามการ์ดนี้";
  return "ระบบจะจำลองการเปิดไม้ตามการ์ดนี้";
}
