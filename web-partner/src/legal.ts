/** Owner replaces content/terms.th.txt before public signup. Versions must match API. */

export type TermsMeta = {
  terms_version?: string;
  min_deposit_usdt?: string;
  fee_default_pct?: string;
  min_withdraw_usdt?: string;
  min_convert_usdt?: string;
  close_min_days?: number;
  request_ttl_hours?: number;
};

export type TermsSection = {
  title: string;
  items: string[];
};

export type TermsDoc = {
  heading: string;
  party: string;
  sections: TermsSection[];
};

const TERMS_VERSION_DEFAULT = "2026-12-14";
const DEFAULTS = {
  min_deposit_usdt: "100",
  fee_default_pct: "50",
  min_withdraw_usdt: "10",
  min_convert_usdt: "10",
  close_min_days: 30,
  request_ttl_hours: 24,
} as const;

function partnerPct(feeDefaultPct: string): string {
  const fee = Number(feeDefaultPct);
  if (!Number.isFinite(fee)) return String(100 - Number(DEFAULTS.fee_default_pct));
  return String(Math.round((100 - fee) * 100) / 100);
}

export function buildTerms(meta?: TermsMeta | null): TermsDoc {
  const version = meta?.terms_version || TERMS_VERSION_DEFAULT;
  const minDeposit = meta?.min_deposit_usdt || DEFAULTS.min_deposit_usdt;
  const feePct = meta?.fee_default_pct || DEFAULTS.fee_default_pct;
  const minWithdraw = meta?.min_withdraw_usdt || DEFAULTS.min_withdraw_usdt;
  const minConvert = meta?.min_convert_usdt || DEFAULTS.min_convert_usdt;
  const closeDays = meta?.close_min_days ?? DEFAULTS.close_min_days;
  const ttlHours = meta?.request_ttl_hours ?? DEFAULTS.request_ttl_hours;
  const partnerShare = partnerPct(feePct);

  return {
    heading: `ข้อตกลงการเป็นพาร์ทเนอร์ NormFintech · เวอร์ชัน ${version}`,
    party: "คู่สัญญา: [เจ้าของใส่ชื่อบุคคล/นิติบุคคล]",
    sections: [
      {
        title: "1. ลักษณะการรับจ้างงาน",
        items: [
          "ผู้ให้บริการรับบริหารพอร์ตสินทรัพย์ดิจิทัลแทนพาร์ทเนอร์ด้วยระบบเทรดอัตโนมัติ พาร์ทเนอร์ไม่ต้องเทรดเอง",
          "ไม่มีการรับประกันผลตอบแทน พอร์ตอาจขาดทุนบางส่วนหรือทั้งหมด ผลในอดีตไม่ยืนยันผลในอนาคต",
          "พาร์ทเนอร์ไม่ใช่ลูกจ้างของผู้ให้บริการ และผู้ให้บริการไม่ใช่ลูกจ้างของพาร์ทเนอร์",
        ],
      },
      {
        title: "2. การฝากและเพิ่มทุน",
        items: [
          `ฝากขั้นต่ำครั้งละ ${minDeposit} USDT คิดเป็นบาทตามอัตราที่แสดงในหน้าแจ้งฝาก ณ เวลาแจ้ง`,
          "ยอดเข้าพอร์ตเมื่อแอดมินยืนยันรับเงินแล้วเท่านั้น",
          "เพิ่มทุนได้ตลอดเวลา ด้วยเงื่อนไขเดียวกับการฝาก",
        ],
      },
      {
        title: "3. การถอน ทบกำไร และปิดพอร์ต",
        items: [
          `ถอนได้เฉพาะส่วนกำไร ขั้นต่ำ ${minWithdraw} USDT`,
          `ทบกำไรเข้าทุน ขั้นต่ำ ${minConvert} USDT`,
          `ปิดพอร์ตและรับทุนคืนได้เมื่อเปิดพอร์ตครบ ${closeDays} วัน`,
          `ทุกคำขอต้องรอแอดมินยืนยัน คำขอที่ไม่ยืนยันภายใน ${ttlHours} ชั่วโมงจะหมดอายุ`,
        ],
      },
      {
        title: "4. ส่วนแบ่งจากการทำงาน",
        items: [
          `ผู้ให้บริการได้ส่วนแบ่ง ${feePct}% ของกำไรส่วนที่เกินทุน พาร์ทเนอร์ได้ ${partnerShare}%`,
          "ถ้าไม่มีกำไร ไม่มีส่วนแบ่ง และไม่มีค่าธรรมเนียมอื่น",
          "ส่วนแบ่งคิดตอนถอนกำไร ทบกำไร หรือปิดพอร์ต อัตราเฉพาะรายจะแสดงในการ์ดพอร์ต",
        ],
      },
      {
        title: "5. การยุติ",
        items: [
          "พาร์ทเนอร์ยุติได้ด้วยการปิดพอร์ตตามข้อ 3 ผู้ให้บริการยุติได้โดยคืนมูลค่าพอร์ตหลังหักส่วนแบ่งตามข้อ 4",
        ],
      },
    ],
  };
}

export const PRIVACY_BODY = `ประกาศความเป็นส่วนตัว (ฉบับร่าง — เจ้าของใส่ข้อความจริงก่อนเปิดสาธารณะ)

เวอร์ชัน: 2026-11-28

ตาม พ.ร.บ.คุ้มครองข้อมูลส่วนบุคคล พ.ศ. 2562 มาตรา 23 ประกาศนี้แจ้งให้ทราบก่อนหรือขณะเก็บข้อมูล

1. วัตถุประสงค์: เปิดและดูแลบัญชีพาร์ทเนอร์ ยืนยันตัวตน และติดต่อเรื่องฝากถอน
2. ข้อมูลที่จำเป็นต่อสัญญา: บัญชี LINE (ระบบสร้างชื่อบัญชีให้) หากไม่ให้จะสมัครไม่ได้
3. ข้อมูลที่เก็บและระยะเวลา: ข้อมูลบัญชี บันทึกการยอมรับเอกสาร และข้อมูลรับเงิน ตามระยะที่จำเป็นต่อการให้บริการและข้อพิพาท
4. ผู้ที่อาจได้รับข้อมูล: ผู้ให้บริการโฮสต์ที่จำเป็น และแอดมินที่ดูแลพอร์ต
5. ผู้ควบคุมข้อมูล: เจ้าของบริการ NormFintech · ช่องทางติดต่อตามที่ระบุบนเว็บไซต์
6. สิทธิของเจ้าของข้อมูล: เข้าถึง แก้ไข ลบ คัดค้าน ถอนความยินยอมเมื่อใช้ฐานยินยอม และร้องเรียนต่อ สคส.

เลขบัญชีธนาคารเก็บตอนกรอกข้อมูลรับเงิน ไม่เก็บในฟอร์มสมัคร
`;
