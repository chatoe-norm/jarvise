/** Row menus for the partner page. Each entry opens the same draft the old button opened. */

export type PartnerMenuDraft =
  | { kind: "dep"; name: string; amount: string }
  | { kind: "cost"; name: string; new_cost: string; reason: string }
  | { kind: "invite" | "unbind" | "cv" | "wd" | "close"; name: string }
  | { kind: "share" };

export type PartnerMenuEntry = { label: string; draft: PartnerMenuDraft };

export function partnerMenuEntries(name: string, feeSource: string | undefined): PartnerMenuEntry[] {
  const entries: PartnerMenuEntry[] = [
    { label: "ฝาก", draft: { kind: "dep", name, amount: "" } },
    { label: "ปรับทุน", draft: { kind: "cost", name, new_cost: "", reason: "" } },
    { label: "เชิญ", draft: { kind: "invite", name } },
    { label: "ยกเลิกผูก", draft: { kind: "unbind", name } },
    { label: "ทบกำไร", draft: { kind: "cv", name } },
    { label: "ถอนกำไร", draft: { kind: "wd", name } },
    { label: "ปิดพอร์ต", draft: { kind: "close", name } },
  ];
  if (feeSource !== "admin") entries.push({ label: "ตั้งส่วนแบ่ง", draft: { kind: "share" } });
  return entries;
}

export type WebApprovalAction = {
  label: string;
  status: "approved" | "rejected";
  disabled: boolean;
};

/** Same approve/reject choices as the old account buttons. `locked` disables every item. */
export function webApprovalActions(status: string, locked: boolean): WebApprovalAction[] {
  const items: Omit<WebApprovalAction, "disabled">[] = [];
  if (status === "pending") {
    items.push({ label: "อนุมัติ", status: "approved" }, { label: "ปฏิเสธ", status: "rejected" });
  } else if (status === "rejected") {
    items.push({ label: "อนุมัติ", status: "approved" });
  } else if (status === "approved") {
    items.push({ label: "ปฏิเสธ", status: "rejected" });
  }
  return items.map((item) => ({ ...item, disabled: locked }));
}

export type DueMenuKind = "resend" | "paid" | "fix" | "carry";

export type DueMenuAction = { label: string; kind: DueMenuKind };

/** Actions that the due cards used to show as buttons. Empty when the row had none. */
export function dueMenuActions(section: string, requestId: string | undefined): DueMenuAction[] {
  if (section === "due" && requestId) return [{ label: "ส่งปุ่ม 📤 อีกครั้ง", kind: "resend" }];
  if (section === "awaiting") {
    return [
      { label: "บันทึกโอนบาท", kind: "paid" },
      { label: "แก้รายการ", kind: "fix" },
    ];
  }
  if (section === "carry") return [{ label: "ชำระเศษ", kind: "carry" }];
  return [];
}
