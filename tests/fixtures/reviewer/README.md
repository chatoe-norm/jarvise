# Provenance

Copied into this repo on 2026-12-14 for the Hermes Reviewer MVP (jobs-side core).

- Source: Trader Specialist, 2026-12-14 (Asia/Bangkok).
- Data: Binance USD-M public closed klines only. No key and no orders.
- `gate.py` is the reference implementation of the rules. Production code is `src/jarvise_review/`. This file stays verbatim, so Ruff does not format it.
- `cards.json`: 7 cards. R1–R4 reject, P1–P2 pass, M1 cannot_assess.
- `cards_probes.json`: 9 cards that each fail exactly one rule.
- Entry, stop, and target on R1–R4 are reconstructed. The note below is the original reconstruction record.
- Fetch scripts and the kline cache were not copied.

# Jarvise Reviewer MVP — ชุดการ์ดทดสอบตายตัว (7 ใบ)

สร้างโดย Trader Specialist เมื่อ 2026-12-14 (Asia/Bangkok) | ข้อมูล: Binance USD-M **public** klines (แท่งที่ปิดแล้วเท่านั้น) | ไม่ใช้ key, ไม่แตะ order

## ไฟล์
| ไฟล์ | หน้าที่ |
|---|---|
| `cards.json` | การ์ด 7 ใบ + klines ดิบ (4h 300 แท่ง / 1h 200 แท่ง ของเหรียญและ BTC) รันออฟไลน์ได้ |
| `cards_probes.json` | การ์ดเสริม 9 ใบ (ไม่นับใน 7) ที่ "พลาดข้อเดียว" จริง ๆ ใช้ทำ mutation test (ปิดเกณฑ์นั้นแล้วต้องกลับเป็น pass) |
| `gate.py` | โค้ดอ้างอิงของเกณฑ์ (Wilder ADX/DI/ATR 14, swing, เช็กทุกข้อ) stdlib ล้วน |
| `verify.py` | ตรวจออฟไลน์: `python3 verify.py` ต้องขึ้น ALL OK (ตอนนี้ผ่านทั้งหมด) |
| `build_cards.py`, `scan.py`, `diag.py`, `bn_public.py` | สคริปต์ที่ใช้สร้าง/สแกน/เทียบตัวเลข (ดึง klines ผ่าน public endpoint) |

## ตารางสรุป (เวลา as_of = เวลาที่ Jarvise ออกสัญญาณ; ใช้เฉพาะแท่งที่ปิดแล้ว ณ เวลานั้น)
| ID | เหรียญ/ฝั่ง | as_of (BKK) | แท่ง 4h ที่ปิดล่าสุด (BKK / UTC) | entry / stop / tp | ADX (Δ3) | +DI / −DI (gap) | ตำแหน่งในกรอบ | reachable R | BTC | verdict | เกณฑ์ที่ไม่ผ่าน |
|---|---|---|---|---|---|---|---|---|---|---|---|
| R1 | DOGEUSDT short | 12-13 05:08 | 12-13 03:00 / 12-12 20:00 | 0.04771 / 0.04922 / 0.04777* | 26.72 (−1.26) | 12.50 / 19.42 (6.92) | 56.1% | −0.04* | ชนแนวต้าน 4h 48,146.9 ไม่มีแท่งปฏิเสธ (ADX 16.20) | **reject** | adx_rising, not_mid_range, opposing_zone_distance, reachable_r, btc_check |
| R2 | BNBUSDT short | 12-13 05:08 | 12-13 03:00 / 12-12 20:00 | 450.39 / 454.42 / 445.14* | 24.83 (−4.59) | 15.39 / 17.65 (2.26) | 84.7% | 1.30* | เหมือน R1 | **reject** | adx_min, adx_rising, di_gap, reachable_r, btc_check |
| R3 | SOLUSDT short | 12-14 01:10 | 12-13 23:00 / 12-13 16:00 | 57.66 / 58.84 / 56.89* | 27.89 (−2.19) | 14.22 / 21.83 (7.62) | 45.8% | 0.65* | ติดแนวต้านเดิม (ADX 12.40) | **reject** | adx_rising, structure, not_mid_range, reachable_r, btc_check |
| R4 | ADAUSDT short | 12-14 01:10 | 12-13 23:00 / 12-13 16:00 | 0.1238 / 0.12689 / 0.12325* | 20.60 (−0.91) | 13.45 / 19.84 (6.39) | 33.3% (ขอบล่างของแถบกลาง) | 0.18* | เหมือน R3 | **reject** | adx_min, adx_rising, structure, not_mid_range, reachable_r, btc_check, majors_mutex (SOL short ค้างอยู่) |
| P1 | SOLUSDT **long** | 2026-09-19 23:00 | 09-19 23:00 / 09-19 16:00 | 111.61 / 110.87 / 114.09 | 39.82 (+4.07) | 35.09 / 10.28 (24.80) | 14.5% | 3.36 | ชัด (BTC ADX 37.9 ขึ้น) | **pass** | — |
| P2 | XRPUSDT **short** | 2026-12-06 03:00 | 12-06 03:00 / 12-05 20:00 | 0.7322 / 0.77025 / 0.64856 | 58.30 (+3.85) | 6.98 / 41.55 (34.57) | 73.9% | 2.20 | ชัด (BTC ลง ADX 54.3) | **pass** | — |
| M1 | XRPUSDT short | = P2 | = P2 | = P2 | — | — | — | — | — | **cannot_assess** | ไม่มี account_snapshot (เป็น majors → เช็ก mutex ไม่ได้) |

\* = **reconstructed** ดูด้านล่าง. ตัวเลขเต็ม (ATR1h, range high/low, opposing edge, span/ATR, BTC level, ผลของแต่ละเช็ก) อยู่ใน cards.json → `computed` / `checks`.

## สิ่งที่ "สร้างใหม่" (reconstructed) และข้อสมมติ — อ่านก่อนใช้
1. **ข้อความการ์ดต้นฉบับ (entry/stop/tp) กู้ไม่ได้**: SearchTranscripts/ReadTranscript ในรอบนี้ตอบว่า "no record of what was said" จึงสร้างใหม่ทั้ง 4 ใบ R: entry = ราคาปิดแท่ง 4h ที่ปิดล่าสุด, stop = swing extreme ± 0.30×ATR(1h), tp = swing ฝั่งตรงข้ามที่ใกล้สุด ∓ 0.25×ATR(1h) (`levels_source` ในไฟล์ระบุไว้) ดังนั้น **reachable R ของ R1–R4 ไม่ใช่ตัวเลขเดียวกับของคุณ Chana** — ถ้าได้ข้อความการ์ดจริง ให้แทนค่า entry/stop/tp แล้วรัน build_cards.py ใหม่
2. **as_of ไม่ใช่เวลาปิดแท่ง**: 05:08 BKK อยู่กลางแท่ง 4h (แท่งปิด 03:00 BKK, UTC 20:00) จึงใช้แท่งที่ปิดแล้วเท่านั้น (4h) และ 1h ที่ปิดล่าสุด
3. **Account snapshot เป็น stub**: R1–R3, P1, P2 = ว่าง; R4 = มี SOL short pending (จำลองว่า R3 ถูกวางไว้แล้ว) R2 ปล่อยว่างตามที่คุณ Chana ระบุเฉพาะ R3/R4; ถ้าใส่ DOGE short pending ให้ R2 จะมี majors_mutex เพิ่ม verdict ยัง reject เหมือนเดิม
4. **นิยามที่ผมตั้งเอง** (สเปกยังไม่ล็อก ควรให้ Architecture ยืนยัน): swing = fractal k=2 (strict) ยืนยันหลังผ่านไป 2 แท่ง; structure = 2 swing ล่าสุดของแต่ละฝั่ง; กรอบ = swing high/low ล่าสุดบน 4h, ตำแหน่ง = (entry−low)/(high−low), แถบกลาง **รวมขอบ** 33–67%; opposing zone/edge = swing ตรงข้ามที่ใกล้สุดใน 120 แท่ง 4h (ไม่แบ่งระดับความแข็ง); swing extreme สำหรับ stop = swing ล่าสุดหรือ high/low ของ 2 แท่งล่าสุด (แท่งที่ยังไม่ยืนยัน) ถ้ายิ่งกว่า; ถ้าไม่มี opposing edge ใน 120 แท่ง → เช็ก zone/TP ผ่านแบบ "open air" (ผมเลือกการ์ด P ที่มี edge จริงทั้งคู่)
5. **BTC check**: ระดับ = BTC swing 4h ที่ใกล้สุดที่อยู่เหนือ (หรือพ้นไปไม่เกิน 0.5×ATR1h) ราคาปิด 1h ล่าสุด; "กดอยู่" = high ของ 1h ล่าสุด 3 แท่งเข้าเขต level−0.5×ATR1h; "แท่งปฏิเสธ" = 1h ล่าสุดเป็นแท่งแดงและปิดต่ำกว่าเขตนั้น → ถ้ากดอยู่และไม่มีแท่งปฏิเสธ = reject. **ฝั่ง long ใช้กระจก (แนวรับ BTC) = สมมติฐาน** (ใช้ใน P1, ผ่านเพราะสถานะ clear). BTC ไม่เช็กตัวเอง
6. **Majors mutex** ใช้ `account_snapshot.majors_open_or_pending` (symbol, side, kind=position|pending); non-majors ไม่เช็ก; majors ที่ไม่มี snapshot = cannot_assess
7. **cannot_assess** ยังครอบคลุม: klines ขาด, แท่งน้อยกว่า 120 (4h) / 40 (1h), หรือแท่งสุดท้ายเก่ากว่า 1 แท่งจาก as_of (stale)
8. **P1/P2 คือ "ผ่านเกณฑ์"** ไม่ใช่คำทำนายกำไร: ในข้อมูลจริง 12 แท่ง 4h ถัดไป ทั้งคู่โดน stop (info_only_forward_outcome, ห้ามใช้เป็น oracle). ผลสแกนเต็ม 496 จุดผ่านเกณฑ์ใน 28 เหรียญ/~85 วัน แต่ส่วนใหญ่เป็นแท่งที่ราคาหลุดกรอบไปแล้ว (ไม่มี edge จริง R=2 เทียม) จึงกรองเหลือ 39 จุดที่มี edge จริง + ตำแหน่งสมเหตุสมผล (short ≥67%, long ≤33%) แล้วเลือกจาก majors ที่ margin กว้างและ BTC ชัด; P1 ADX 39.8 / R 3.36, P2 ADX 58.3 / R 2.20 (ตำแหน่ง 73.9% เกินแถบกลาง 6.9 จุด; not_local_range ของ P1 ผ่านแค่ 3.58× ATR vs เกณฑ์ 3×)

## เทียบกับตัวเลขที่คุณ Chana เช็กไว้ (ไม่บังคับให้ตรง)
| ID | ของคุณ Chana | ของผม (recompute จาก klines) | ต่าง |
|---|---|---|---|
| R1 DOGE | ADX 26.67, Δ3 −1.26, กลางกรอบ, R≈1.0, BTC ADX 16.18 | 26.72, −1.26, 56.1% (กลาง), R **−0.04**, BTC 16.20 | ADX +0.05 เล็กน้อย; **R ต่างมาก**: entry (ปิด 4h) 0.04771 อยู่ติดแนวรับ 4h 0.04769 เพียง 0.00002 จึงไม่มีระยะถึง TP — ถ้าการ์ดจริงใช้ entry/TP อื่น R จะต่าง |
| R2 BNB | ADX 24.80, Δ3 −4.58, gap 2.25, R 0.60 | 24.83, −4.59, 2.26, R **1.30** | ADX/Δ/gap ตรงภายใน 0.03; R ต่างเพราะ stop/TP สร้างใหม่ (ยัง < 1.5 → reject) |
| R3 SOL | ADX 28.01, Δ3 −2.21, ตำแหน่ง 53.8%, R 0.56, BTC ADX 12.50 | 27.89, −2.19, **45.8%**, R 0.65, BTC 12.40 | ADX −0.12 (น่าจะต่างที่ warm-up/ช่วงข้อมูล); ตำแหน่งต่าง 8 จุด (นิยามกรอบต่าง) แต่ทั้งคู่อยู่แถบกลาง |
| R4 ADA | ADX 20.65, Δ3 −0.92, ตำแหน่ง 44.3%, R 0.20–0.43 | 20.60, −0.91, **33.3%**, R 0.18 | ตำแหน่งต่าง 11 จุด; ของผมอยู่ที่ขอบล่างของแถบกลางพอดี (33.33% — ถ้าใช้ขอบแบบ exclusive จะไม่ติด not_mid_range แต่ ADX/structure/R/mutex ยังทำให้ reject) |

เพิ่มเติมที่เกณฑ์ผมเจอแต่คุณ Chana ไม่ได้ระบุ (อยู่ใน `expected_failing` แต่ไม่อยู่ใน `must_fail_user_reported`): R1 opposing_zone_distance + btc_check; R3 structure + btc_check (BTC ปิด 1h 47,984 อยู่ในเขต 0.5×ATR1h ใต้แนวต้าน 4h 48,147 ถึงจะ "sideways + เด้ง 15m"); R4 structure + btc_check. **Tester: ถ้าจะ assert แบบเข้ม ให้ใช้ `expected_failing` ทั้งก้อน; ถ้าจะ assert หลวมให้ใช้ `must_fail_user_reported` เป็น subset**

## วิธีใช้ใน CI
- `gate.evaluate(card)` → `{verdict, missing, failing, computed, checks}`; `disable=('adx_min',)` สำหรับ mutation test (B5)
- B1 = R1–R4 reject, B2 = P1,P2 pass, B3 = M1 cannot_assess, B4 = ทุกผลมี adx_4h, di_gap, reachable_r, btc.state (+ btc_adx_4h, btc_4h_di_dir) ใน `computed`
- B5: R1–R4 มีหลายเหตุผลจึงปิด ADX แล้วไม่พลิก; ให้ใช้ `cards_probes.json` (เช่น X_adx_min = SUIUSDT short 2026-12-01 07:00 BKK) — ปิดเช็กนั้นแล้วต้อง pass
- Reviewer จริงต้องได้ input รูปเดียวกับ `klines` + `account_snapshot`; (ตรงกับข้อเสนอให้ Main ส่งข้อมูลมากับการ์ด ไม่ต้องมี tool อ่านเพิ่ม)
