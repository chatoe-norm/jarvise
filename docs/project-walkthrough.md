# Jarvise — คู่มือโครงสร้าง ระบบงาน และขอบเขต MVP

Jarvise ช่วยเจ้าของประเมินตลาด ทดลองเทรดด้วยเงินจำลอง และควบคุมความเสี่ยงก่อนตัดสินใจใช้เงินจริง หัวใจของระบบคือ **ราคามาจากข้อมูลตลาด กฎกำหนดสิ่งที่ทำได้ และเจ้าของควบคุมการเปิดใช้เงินจริง**

คู่มือนี้อิงโค้ดในเครื่อง ณ `865499a1` และไฟล์ประกอบใน workspace วันที่ 31 ธันวาคม 2026 ใช้ดูว่าซอฟต์แวร์รองรับอะไรได้บ้าง สถานะบน VPS ต้องตรวจแยกต่างหาก

## มุมมองเจ้าของ

| ต้องการทราบ | ดูที่ | วิธีตีความ |
|---|---|---|
| มีอะไรต้องตัดสินใจ | Dashboard → Home และ Decisions | ดูเวลาแท่ง สาเหตุที่เสนอ และสิ่งที่บล็อก หากข้อมูลไม่พร้อมให้คง FLAT |
| ผลจำลองดีแค่ไหน | Paper | ดูจำนวนรายการปิดแล้ว EV หลังต้นทุน และ drawdown แยกผลจากการตัดสินใจอัตโนมัติ |
| บัญชีและระบบพร้อมหรือยัง | Exchange และ Ops | ดูความสด สถานะตลาด และ kill switch หากอ่านสถานะไม่ได้ให้บล็อกการอนุมัติ |
| มีคำแนะนำ Futures หรือไม่ | Telegram → Main / Quick | ตรวจ Entry, Stop, Size และความเสี่ยง การส่งคำแนะนำกับการยืนยันคำสั่งเป็นคนละขั้น |
| คู่ค้าดูอะไรได้ | NormFintech PWA และ Partner Admin | แยกบัญชีและคำขอจากพอร์ตจำลอง การยืนยันรายการเงินอยู่ที่เจ้าของผ่าน Telegram |

## เส้นทางข้อมูล

```mermaid
flowchart TD
    Timer[n8n] --> Jobs[Jobs API]
    Jobs --> Ingest[Market ingest]
    Market[Market providers] --> Ingest
    Ingest --> DB[(SQLite / Parquet)]
    DB --> TA[Closed candles and MTF]
    TA --> Risk[Market safety and risk checks]
    Redis[(Redis kill switch)] --> Risk
    Risk -->|Blocked| Flat[FLAT or hold]
    Risk -->|Eligible| Queue[Paper approval queue]
    Queue --> Owner[Dashboard or CLI]
    Queue --> Auto[Optional paper auto-decide]
    Rules[Approved trading rules] --> Q[(Qdrant)]
    Q --> Auto
    Auto -->|Gates pass| Paper[Paper ledger]
    Owner -->|Approve with spot live off| Paper
    Owner -->|Approve with P4-C enabled and caps passed| Spot[Gated spot execution]
    Paper --> Monitor[Risk monitor and reports]
    TA --> Assist[Assist risk checks]
    Assist --> Card[Telegram Main card]
    Card -->|Owner confirms and execution enabled| Futures[Futures execution]
    Card --> Review[Optional dry-run reviewer]
    Timer --> Adapter[Hermes ingest adapter]
    Adapter --> Digest[Research digest]
    Digest --> News[News context and shadow studies]
```

ลูกศรแสดงการส่งข้อมูลและการตัดสินใจ งานที่ตั้งเวลาแยกกันอาจเริ่มได้แม้งานก่อนหน้าไม่สำเร็จ ต้องตรวจเวลาและความครบถ้วนของข้อมูลที่อ่านเสมอ

### โครงสร้างโปรเจกต์

ชื่อในตารางอยู่ใต้ [src](../src) และใช้คำนำหน้า `jarvise_` ยกเว้น `jarvise` ซึ่งเป็นแพ็กเกจหลัก

| กลุ่ม | แพ็กเกจ | สิ่งที่รับผิดชอบ |
|---|---|---|
| ควบคุมระบบ | [jarvise](../src/jarvise) | CLI, Jobs API, ตารางเรียกงานภายใน และการค้นกฎ |
| ข้อมูลและสัญญาณ | ingest, analyze, risk | OHLCV, order book, funding, OI, macro, ตัวชี้วัด และข้อจำกัดความเสี่ยง |
| พอร์ตและตลาด | paper, exchange, trade | บัญชีจำลอง การอ่านยอด และเส้นทาง Spot ที่ต้องเปิดใช้ก่อน |
| ผู้ช่วยเจ้าของ | assist, notify, web | Telegram, คำขอ Partner, การแจ้งเตือน และ FastAPI |
| ข่าวและ AI | intel, context, context_mcp, review | ตรวจแหล่งข่าว สร้างบริบท เปิดข้อมูลที่อนุญาต และให้ความเห็นข้างการ์ด |
| งานทดลองและการวัดผล | trader, trader_writer, obs | Trend guard แบบ Shadow, snapshot บัญชีแบบแยกสิทธิ์ และ metrics |

[web](../web) เป็น Dashboard ของเจ้าของ ส่วน [web-partner](../web-partner) เป็น NormFintech สำหรับ Partner มีระบบเข้าสู่ระบบ ดูยอด และส่งคำขอฝากถอนหรือ KYC ภายใต้สิทธิ์ที่กำหนด

[Docker Compose](../docker-compose.yml) มี 15 services ได้แก่กลุ่มหลัก `redis`, `qdrant`, `n8n`, `jobs`, `web` และกลุ่มตาม profile ต่อไปนี้

| Profile | Services |
|---|---|
| tools | worker |
| acctsnap | account-snapshot |
| obs | prometheus, grafana |
| hermes | hermes, hermes-egress, hermes-dashboard-proxy, hermes-ingest, jarvise-context-mcp, hermes-firecrawl-proxy |

นอกจาก n8n แล้ว [Jobs](../src/jarvise/jobs.py) ยังมีจุดเริ่ม Telegram listener และ Quick monitor ส่วน [Account Snapshot](ops/hermes-account-snapshot.md) มีการควบคุมเปิดใช้แยกต่างหาก

## แผนที่ n8n ทั้ง 22 workflows

[ไฟล์ต้นฉบับ](../infra/n8n/workflows) มี 59 nodes ประกอบด้วย Schedule Trigger 22, HTTP Request 31, IF 5 และ Code 1 จุด HTTP ใช้ POST รวม 27 ปลายทางที่ไม่ซ้ำกัน แบ่งเป็น 27 คำขอไปยัง Jobs และ 4 คำขอไปยัง Hermes Ingest เมื่อนับตามจำนวน node

เวลาตายตัวด้านล่างเป็นเวลาไทย งานแบบช่วงเวลาไม่ระบุนาทีเริ่มต้นจริง ใน JSON มีเพียง `ingest-schedule` และ `rag-refresh` ที่ตั้ง `active=true` การ render, import, publish และเปิดใช้จริงเป็นคนละขั้น

| Workflow | Nodes | รอบตามไฟล์ | สิ่งที่เกิดขึ้น |
|---|---:|---|---|
| [ingest-schedule](../infra/n8n/workflows/jarvise-ingest-schedule.json) | 2 | ทุก 15 นาที | อัปเดตข้อมูลตลาดและตัวชี้วัด |
| [ingest-health](../infra/n8n/workflows/jarvise-ingest-health.json) | 2 | ทุกชั่วโมง | ตรวจความสดและช่องว่างของข้อมูล |
| [rag-refresh](../infra/n8n/workflows/jarvise-rag-refresh.json) | 2 | ทุก 6 ชั่วโมง | เรียกกระบวนการ refresh กฎที่อนุญาต |
| [context-snapshot](../infra/n8n/workflows/jarvise-context-snapshot.json) | 2 | ทุก 15 นาที | คัดเฉพาะตารางที่อนุญาตไปยัง snapshot สำหรับ Hermes |
| [paper-run](../infra/n8n/workflows/jarvise-paper-run.json) | 3 | ทุก 4 ชั่วโมง | สร้างรายการรออนุมัติแล้วเรียกการพิจารณาอัตโนมัติ |
| [paper-expire](../infra/n8n/workflows/jarvise-paper-expire.json) | 2 | ทุกชั่วโมง | จัดการรายการที่พ้นเวลารอ |
| [paper-pending-digest](../infra/n8n/workflows/jarvise-paper-pending-digest.json) | 2 | ทุกชั่วโมง | สรุปคิวรออนุมัติตามเงื่อนไขการแจ้งเตือน |
| [risk-monitor](../infra/n8n/workflows/jarvise-risk-monitor.json) | 2 | ทุก 15 นาที | ตีมูลค่าพอร์ต ตรวจ Stop, profit lock และวงเงินขาดทุน |
| [live-reconcile](../infra/n8n/workflows/jarvise-live-reconcile.json) | 2 | ทุกชั่วโมง | ตรวจคำสั่ง Live ค้างกับตลาด ห้ามนำเข้าหรือ publish เมื่อ Live ปิด |
| [assist-scan](../infra/n8n/workflows/jarvise-assist-scan.json) | 2 | 03:07, 07:07, 11:07, 15:07, 19:07, 23:07 | สแกนตลาดสาธารณะลงแคชแยกเมื่อเปิดใช้ ไม่ส่งคำสั่ง |
| [assist-signal](../infra/n8n/workflows/jarvise-assist-signal.json) | 3 | 00:25 แล้วทุก 4 ชั่วโมง | Explore แล้วคัดคำแนะนำ Main |
| [assist-watch](../infra/n8n/workflows/jarvise-assist-watch.json) | 2 | ทุก 5 นาที | ติดตามสถานะ แจ้งเตือน และกู้คำสั่งที่ยืนยันไว้ตามเงื่อนไข |
| [assist-morning](../infra/n8n/workflows/jarvise-assist-morning.json) | 2 | 08:20 | ประมวลผลรายการที่พักไว้ช่วงกลางคืน |
| [assist-weekly](../infra/n8n/workflows/jarvise-assist-weekly.json) | 2 | จันทร์ 08:30 | สรุปผลผู้ช่วยเทรด |
| [hermes-ingest](../infra/n8n/workflows/jarvise-hermes-ingest.json) | 3 | 07:00 และ 19:00 | สร้างป้ายเวลารอบแล้วขอข่าวจาก adapter |
| [hermes-backfill](../infra/n8n/workflows/jarvise-hermes-backfill.json) | 4 | 07:20 และ 19:20 | ตรวจรอบที่ขาด ส่งซ้ำเฉพาะเมื่อได้รับสิทธิ์ |
| [hermes-firecrawl-monitor](../infra/n8n/workflows/jarvise-hermes-firecrawl-monitor.json) | 2 | 01:47 แล้วทุก 6 ชั่วโมง | ตรวจเครดิตสำหรับการค้นข้อมูล |
| [hermes-reviewer](../infra/n8n/workflows/jarvise-hermes-reviewer.json) | 12 | ทุกนาที | ตรวจว่ามีการ์ดพร้อมรีวิวหรือไม่ จัดการผลและ fallback |
| [news-reaction](../infra/n8n/workflows/jarvise-news-reaction.json) | 2 | 07:30 และ 19:30 | ศึกษาความสัมพันธ์ของข่าวกับแท่งรายวันที่ปิดแล้ว |
| [shadow-veto](../infra/n8n/workflows/jarvise-shadow-veto.json) | 2 | 00:15 แล้วทุก 4 ชั่วโมง | บันทึกผลการคัดกรองเพื่อศึกษา |
| [forward-h3](../infra/n8n/workflows/jarvise-forward-h3.json) | 2 | 07:40 (00:40 UTC) | ทดสอบกลยุทธ์ที่ตรึงไว้ด้วยข้อมูลใหม่และ ledger แยก |
| [weekly-report](../infra/n8n/workflows/jarvise-weekly-report.json) | 2 | จันทร์ 08:00 | สรุปสถานะระบบสำหรับเจ้าของ |

### จุดตัดสินใจที่ควรเปิดดูใน n8n

**Paper และความเสี่ยง** — Trigger → `/jobs/paper-run` → `/jobs/paper-auto-decide` การเรียก API สำเร็จอาจได้ผลว่า skipped ให้ตรวจเหตุผลและ EV gate ด้วย เมื่อเจ้าของกด Approve ระบบตรวจความเสี่ยงอีกครั้ง [เส้นทางอนุมัติ](../src/jarvise_paper/approval.py) แยกการจำลองจาก P4-C รายการหมดเวลาอาจจบแบบไม่มีสถานะให้ปิด ถือฝั่งเดิม หรือปิดเป็น FLAT ตามสถานะที่มีอยู่ Risk monitor ยังทำงานเพื่อลดความเสี่ยงระหว่างเปิด kill switch

**Assist** — `assist-scan` รีเฟรชแคชตลาดสาธารณะใน SQLite แยกเมื่อ `JARVISE_ASSIST_MARKET_SCAN=on` มิฉะนั้นงานคืนสถานะปิด และไม่ส่งคำสั่ง `assist-explore` เก็บข้อมูลโดยไม่ส่งคำแนะนำ หากล้มเหลว n8n ยังเดินต่อไปยัง `assist-signal` ได้ จึงต้องตรวจความสดเอง การส่งการ์ดไม่เปิดสถานะ Futures เส้นทาง Main ต้องมีการยืนยันจากเจ้าของและโหมดที่อนุญาต Watch อาจกู้ protective stop หรือปิดฉุกเฉินสำหรับคำสั่งที่ยืนยันไปแล้ว โดยไม่เปิดสถานะใหม่ Quick มีข้อจำกัดและการเปิดใช้แยกกัน โหมด `JARVISE_QUICK_EXECUTE` เป็น `off`, `dryrun`, `testnet` หรือ `live`

**Hermes Digest** — Code node สร้าง `slot_label` ตามเวลาไทยแล้วส่งไป `/ingest` [adapter](../src/jarvise_intel/digest.py) ตรวจ URL, วันที่ และรูปแบบก่อนเผยแพร่ข่าวสูงสุด 8 รายการ รอบที่ไม่มีข่าวยืนยันใช้ `no_news` ส่วนการเรียกข้อมูลล้มเหลวต้องติดตามแยก [Backfill](../src/jarvise/digest_slot.py) ใช้ผลจาก `/jobs/digest-slot-check` และส่งต่อเฉพาะ `fire=true` โดยคงรอบเดิม

**Hermes Reviewer** — [สัญญา v2](ops/hermes-reviewer.md) กำหนดให้ Jobs ดูแลสิทธิ์และงบประมาณ ส่วน adapter ตรวจคำขอและส่งผลรีวิว กรณีไม่มีข้อมูลพร้อมจบงานทันที

```mermaid
flowchart LR
    T[Every minute] --> P[Prepare] --> B{Bundle present?}
    B -->|Yes| R[Review]
    R --> A{HTTP 200?}
    R -->|No response| L[Release]
    A -->|No| L
    A -->|Yes| F[Finish] --> C{Fallback requested?}
    C -->|Yes| RR[Fallback review] --> AA{HTTP 200?}
    RR -->|No response| LL[Release fallback]
    AA -->|No| LL
    AA -->|Yes| FF[Finish fallback]
```

ทางออก No ของ Bundle และ Fallback requested จบที่ node นั้น มี fallback ได้หนึ่งครั้ง การ release หลัง timeout ไม่รับประกันว่าจะคืนงบ เนื่องจากโมเดลอาจทำงานไปแล้ว ความเห็น Reviewer ไม่มีสิทธิ์แก้หรือระงับการ์ด Main

## MVP และขอบเขต

| ระยะ | ความสามารถในโค้ด | ขอบเขต |
|---|---|---|
| P0–P1 | เก็บข้อมูล วิเคราะห์ และแสดง Dashboard | ใช้แท่งปิดแล้ว คำนวณ EMA 20/200, ATR 14 และ RSI 14 เมื่อข้อมูลพร้อม |
| P2 | จำลองการเทรดและติดตามผล | คิดค่าธรรมเนียมและ slippage ตรวจ Stop และ drawdown |
| P3 | อ่านบัญชี Exchange | ดูยอดโดยแยกสิทธิ์อ่านจากสิทธิ์ซื้อขาย |
| P4 | อนุมัติ ปฏิเสธ และหมดเวลา | มีคิวและประวัติการตัดสินใจ |
| P4-C | ส่งคำสั่ง Spot แบบจำกัดขนาดหลัง Approve | ปิดโดยค่าเริ่มต้น (`JARVISE_LIVE_TRADING`) ต้องผ่าน [Live checklist](ops/live-enable-checklist.md) และเจ้าของเปิดใช้ เส้นทางนี้ไม่ใช่ Assist Futures |
| P5 | การเทรดเงินจริงอัตโนมัติ | นอก MVP ต้องพิสูจน์เสถียรภาพของ P4-C และได้รับอนุมัติอีกขั้น |

ส่วนต่อยอดประกอบด้วย MTF, Telegram Futures, Quick, NormFintech, Hermes, Shadow และ Forward H3 การประเมินแต่ละส่วนแยกจากการอนุมัติเงินจริง คงเกณฑ์ 0.55/0.70, Stop เริ่มต้น 1.5× ATR, `same_side_hold`, เพดานพอร์ต และ EV latch ตาม [กฎโครงการ](../AGENTS.md)

NotebookLM และ Qdrant เก็บกฎการเทรดที่อนุญาต Hermes เป็นข้อมูลวิจัย ห้ามนำข่าวเข้า doctrine หรือใช้เพิ่ม confidence กำหนดขนาด หรือสร้างคำสั่งซื้อขายโดยตรง

## ตรวจ baseline ซ้ำในเครื่อง

หลังติดตั้ง Python project ตาม [README](../README.md) ให้รันจากราก repo คำสั่งแรกอ่านเฉพาะโครงสร้าง ไม่เปิดฐานข้อมูล คำสั่งที่สองใช้เฉพาะไฟล์ SQLite ในเครื่องที่หยุดเขียนแล้วและไม่มีรายการค้างใน WAL หรือ journal

```powershell
.\.venv\Scripts\python.exe scripts/project_baseline.py
.\.venv\Scripts\python.exe scripts/project_baseline.py --paper-snapshot data/analytics/jarvise.db --as-of 2026-12-31T21:48:24+07:00
```

- รายงาน JSON แสดงเวลา trigger, ปลายทาง และจำนวน node แยกตาม workflow โปรแกรมคืนข้อผิดพลาดหากพบ node ขาดการเชื่อมต่อหรือปลายทางที่ไม่รองรับ ไม่นำเข้า workflow และไม่เรียก API
- ระบุ `--as-of` พร้อมเขตเวลาเพื่อทำซ้ำ หรือใช้เวลาปัจจุบันโดยละตัวเลือกนี้ จับคู่ FIFO จากประวัติถึงเวลาตัดยอดก่อนกรองตามเวลาปิดในช่วง 30 วัน รวม `stop_hit` และหักค่าธรรมเนียมทั้งสองขา ราคาที่บันทึกรวมผลจาก slippage แล้ว
- ตรวจ `checkout_head` และ `source_file` ก่อนเทียบผล สคริปต์อ่านไฟล์ใน worktree ที่รันรวมถึงงานที่ยังไม่ commit และรายงาน SHA ของ HEAD เมื่อหาได้ ดู `first_fill_ms`, `last_fill_ms`, จำนวนคู่ที่จับไม่ได้ และขาที่ยังเปิดควบคู่กับ EV หน่วยดอลลาร์ต่อรายการปิด Drawdown คิดเฉพาะผลที่รับรู้แล้วจากทุนจำลองมาตรฐาน กลุ่ม `auto_30d` ใช้ประเภทการตัดสินใจเดียวกับระบบรายงาน Paper
- `window_30d` ใช้เวลาล่าสุดจากการจับคู่ซื้อขายหรือการสร้างคิว Paper ที่ไม่เกินเวลาตัดยอด แสดงเวลาและอายุหลักฐาน แยกจากเวลาสร้างไฟล์ สถานะ `observed` หมายถึงพบกิจกรรมอย่างน้อยหนึ่งครั้งในช่วง 30 วัน จำนวน 0 หมายถึงไม่พบรายการปิดในกลุ่มนั้นภายในไฟล์เท่านั้น ยังยืนยันความครบถ้วนของช่วงเวลาหรือสถานะระบบจริงไม่ได้
- ถ้าเหตุการณ์ล่าสุดเก่ากว่า 30 วัน (`stale`) หรือไม่มีหลักฐาน (`no_evidence`) ค่า `auto_30d` และ `by_decision_source_30d` เป็น `null` ค่า `null` หมายถึงยังไม่ทราบ ไม่ใช่ศูนย์รายการ ผลสะสมยังคงอ่านได้ตามประวัติ ค่า EV ที่ไม่มีตัวอย่างเป็น `null` เสมอ
- `data/analytics/jarvise.db` เป็น ledger ในเครื่อง รายการเติมล่าสุดคือ 2026-10-15 ไม่ใช่ผลของ VPS ถ้าตัดยอดในเดือนธันวาคม ไฟล์นี้จึงเป็น `stale` และ `auto_30d` เป็น `null` ไม่ใช่ผลงานปัจจุบัน และไม่ใช่ศูนย์รายการ
- หากขาดทุน ให้แยกผล Stop, FLAT และการปิดเองจาก `losses_by_exit` ตรวจคุณภาพข้อมูลและต้นทุนก่อนสรุปสาเหตุ ห้ามนำรายงานย้อนหลังนี้ไปปลด EV gate

### หลักฐานที่ต้องใช้ก่อนสรุปว่าระบบดีขึ้น

| ประเด็น | วิธีประเมิน | สิ่งที่ยังสรุปจากไฟล์ไม่ได้ |
|---|---|---|
| ความเสถียร | เทียบจำนวนรอบที่ควรเกิดกับ execution จริง แยกสำเร็จ ข้ามงาน ล้มเหลว และรอบหาย | สถานะ n8n จริงและความพร้อมของ VPS |
| ประสิทธิภาพ | ดูผลต่างของ `jarvise_job_runs_total` และผลรวมเวลาหารจำนวนงานในช่วงเดียวกัน ใช้เวลาแต่ละรอบเพื่อหา p50/p95 | เวลาจริงและอัตราผิดพลาดจากตารางเวลาเพียงอย่างเดียว |
| คุณภาพข่าว | ตรึงหลักฐาน ณ เวลาตัดยอด เทียบเหตุการณ์ที่ยืนยันแล้ว ข่าวตกหล่น ข่าวซ้ำ ข้อความไร้หลักฐาน และโทเคนรวมทุกครั้งที่ลองใหม่ | ความถูกต้องของเนื้อหาจาก URL ที่ผ่าน allowlist หรือ fixture |
| ผลของ AI | เปรียบเทียบการ์ดและผล Shadow จากข้อมูลที่มีอยู่ก่อนปิดแท่ง แยกตาม regime ใช้ช่วงทดสอบภายหลังที่กันไว้ | ผลจากข้อมูลที่ไม่มีเวลายืนยันหรือเก็บหลังเหตุการณ์ |
| ความพร้อมด้านความเสี่ยง | ตรวจ Stop coverage, เหตุการณ์กู้คืนที่ไม่ทราบผล และ EV ของกลุ่มอัตโนมัติที่ปิดหลังการเปลี่ยนแปลง | ความพร้อมใช้เงินจริงจากการทดสอบโครงสร้าง |

เปลี่ยนวิธีทดลองทีละอย่าง เช่น รวมข่าวซ้ำก่อนสรุป ใช้ช่วงเวลา รุ่นโมเดล และหลักฐานชุดเดียวกัน บันทึกจำนวนตัวอย่างและข้อมูลที่ขาด ปฏิเสธผลประหยัดที่เกิดจากข่าวสำคัญตกหล่นหรือความล้มเหลวที่ถูกซ่อน เก็บการทดลองแยกจากระบบจริง

อ่านต่อใน [คู่มือใช้งาน](product-usage.md) และ [บริบทโครงการ](../PROJECT_CONTEXT.md)
