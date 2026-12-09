/** Thai bank labels accepted by partner_kyc.resolve_bank (closed set). */

export type BankOption = { code: string; label: string };

export const BANK_OPTIONS: BankOption[] = [
  { code: "KBANK", label: "กสิกรไทย" },
  { code: "SCB", label: "ไทยพาณิชย์" },
  { code: "BBL", label: "กรุงเทพ" },
  { code: "KTB", label: "กรุงไทย" },
  { code: "BAY", label: "กรุงศรีอยุธยา" },
  { code: "TTB", label: "ทหารไทยธนชาต" },
  { code: "GSB", label: "ออมสิน" },
  { code: "BAAC", label: "ธ.ก.ส." },
  { code: "GHB", label: "อาคารสงเคราะห์" },
  { code: "KKP", label: "เกียรตินาคินภัทร" },
  { code: "CIMBT", label: "ซีไอเอ็มบีไทย" },
  { code: "UOBT", label: "ยูโอบี" },
  { code: "LHB", label: "แลนด์แอนด์เฮ้าส์" },
  { code: "TISCO", label: "ทิสโก้" },
  { code: "ICBCT", label: "ไอซีบีซี" },
  { code: "IBANK", label: "อิสลาม" },
];

export function buildKycFormText(fields: {
  realName: string;
  phone: string;
  bankLabel: string;
  accountNo: string;
  holderName: string;
}): string {
  return [
    "ข้อมูลรับเงิน",
    `ชื่อจริง: ${fields.realName.trim()}`,
    `เบอร์: ${fields.phone.trim()}`,
    `ธนาคาร: ${fields.bankLabel.trim()}`,
    `เลขบัญชี: ${fields.accountNo.trim()}`,
    `ชื่อบัญชี: ${fields.holderName.trim()}`,
  ].join("\n");
}
