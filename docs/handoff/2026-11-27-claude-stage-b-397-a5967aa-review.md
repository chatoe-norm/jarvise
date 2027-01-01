ผมอ่านและตรวจโค้ดครบแล้ว กำลังเขียนรีวิวฉบับสุดท้ายตอนนี้ ผมไม่ได้เปิดไฟล์ใน `tmp-hermes-iso/` และไม่ได้เข้าถึง VPS, Docker หรือ secret ใดเลย

# Claude Stage B RE-REVIEW: PR #397 (Hermes Stage A, dormant)

## 1. ผู้รีวิวและขอบเขต

- **ผู้รีวิว:** Claude, Sonnet 5.5 (`claude-sonnet-5-5`) ผ่าน Claude Code
- **Head ที่รีวิว:** `a5967aa4fc29b42323db7a608a4a475ba25b070e` ยืนยันด้วย `git rev-parse HEAD` ตรงกับที่ระบุ
- **Previously reviewed head:** `c379ff2e633d7cfde303e76066ffbd20b1342283`
- **Base:** `438e68785e7c3389fa1529be3b88c498c48ce3b4`
- **Delta:** `c379ff2..a5967aa` ครบ 17 ไฟล์ (+1022/−136)
- **อ่านไฟล์เต็มที่ head ใหม่:** `digest.py`, `policy.py`, `app.py`, `gateway.py`, `init-hermes-plugins.sh`, `config.yaml.template`
- **อ่านเฉพาะ diff:** `egress.py`, `vps-deploy.sh`, renderer, isolation script, docs, compose, `.env.example`, fixture, MCP wrapper
- **อ่านเฉพาะส่วนที่เกี่ยว:** `tests/test_hermes_intel.py` และ `tests/test_hermes_compose.py`
- **อ่าน parser ปลายทาง:** `parse_digest_text` ใน `news_sources.py`
- **ไม่ได้เปิด:** `tmp-hermes-iso/`, `.env`, PEM, ledger หรือ VPS
- **ไม่ได้รัน:** tests, linters และ Docker
- **การรันที่ทำ:** มีเพียง `python -I -c` หนึ่งครั้ง เรียก `allow_source_url` กับ URL ตัวอย่างเพื่อยืนยันผลของ finding F3 ไม่มีการเขียนไฟล์
- **หลักฐาน CI:** run 45871597741 เขียวบน head นี้ พิสูจน์ได้เพียง unit test, static compose test และ image build ไม่พิสูจน์พฤติกรรมของ container หรือ Hermes runtime
- **Tooling:** `AskUserQuestion` ไม่มีในเซสชันนี้ จึงถามเรื่อง PHPCS/PHPStan ไม่ได้ และไม่ได้รันทั้งสองตัว (ไม่เกี่ยวกับ repo Python)
- **Plan mode:** ไม่มี tool เขียนไฟล์ จึงไม่ได้สร้างไฟล์แผน ผลรีวิวทั้งหมดอยู่ใน stdout นี้

## 2. Findings

### F1 (P2). เส้นทาง resume หลัง restart ข้ามการตรวจ runtime identity (R8) และ budget-exhausted

- **ที่:** `app.py:152-216` (เฉพาะ `current.status in TERMINAL_OK` ที่ `:176`, `:202`) เทียบกับ `gateway.py:255-262` (`wait_for_run`)
- **Trigger:** adapter restart ขณะ run ยัง `running`/`unknown` แล้ว run ไปจบเป็น `completed` ที่ฝั่ง gateway เมื่อเรียก ingest ซ้ำ `get_run` จะคืน `completed`
- **ปัญหา:** เส้นทางนี้ validate และ publish ผลลัพธ์โดยไม่เรียก `assert_runtime_identity` และไม่ตรวจ `iteration_budget_exhausted`
  - เส้นทางปกติ (`wait_for_run`) ตรวจทั้งสองอย่าง
  - meta ใช้ `result_runtime.get("provider") or cfg.provider` จึงบันทึก provider/model ตาม config แทนของจริงเมื่อ runtime ว่าง
  - ผลคือ digest ที่ได้จากการ recovery ไม่ผ่านเงื่อนไข "fail closed on missing runtime" ที่ R8 ปิดไว้
- **Fix เล็กสุด:** ใน resume branch เรียก `assert_runtime_identity(gateway, current.runtime)` และ error-code check เดียวกับ `wait_for_run` ก่อน validate ควรแยกเป็นฟังก์ชันร่วม `finalize_completed(cfg, run)` ที่ทั้งสองเส้นทางใช้ แล้วเพิ่มเทสต์ resume ที่ runtime ว่างหรือไม่ตรง ต้องได้ `provider_mismatch` และไม่ publish

### F2 (P2). `provider_error` กลาง polling ถูกบันทึกเป็น `failed_terminal` ทำให้เกิด run ที่สองโดยที่ run แรกอาจยังวิ่งอยู่

- **ที่:** `app.py:321` (`exc.category == "provider_error"` ถูกเขียนเป็น `failed_terminal`) ร่วมกับ `gateway.py:255` (`get_run` ใน loop ไม่ครอบ error) และ `_next_attempt` (`app.py:91-107`)
- **Trigger:**
  - GET `/v1/runs/{id}` สะดุดชั่วคราวระหว่างรอ (URLError, HTTP 5xx) ภายในเวลาสูงสุด 600 วินาที
  - ตัว run ยัง `running` อยู่ที่ gateway และเสียเงินต่อ
  - adapter เขียน `failed_terminal` พร้อม `run_id` แล้วตอบ 502
  - การเรียกซ้ำครั้งถัดไป (เช่น n8n retry) ได้ `attempt=2` พร้อม key ใหม่ `-a2` และสร้าง run ที่สอง
  - run แรกไม่ถูก stop และไม่ถูก GET ยืนยันก่อน
- **ปัญหา:** ขัดกับข้อกำหนดข้อ 3 ที่ว่า retry ได้เฉพาะ terminal ที่ยืนยันแล้ว และห้ามมี run ที่สองเมื่อสถานะ run แรกไม่ทราบ
  - ผลกระทบถูกจำกัดที่ 2 run ต่อ slot แต่ run ทั้งสองอาจทับซ้อนกันและเสียเงินพร้อมกัน
  - กรณี `create_run` ได้ HTTP 5xx หรือ URLError ที่คำตอบหายหลังฝั่ง server สร้าง run แล้ว ก็ตกเส้นทางเดียวกัน
- **ผลข้างเคียงรอง:**
  - `TERMINAL_FAIL` (`gateway.py:14-21`) มีสตริง `"unknown"`
  - ถ้า gateway ตอบสถานะ `unknown` จะถูกตีเป็น terminal ที่ยืนยันแล้ว ซึ่งเปิดทางให้ run ที่สอง
  - สถานะที่ upstream ส่งจริงยังไม่ได้ยืนยันในการรีวิวนี้ (ไม่ได้ดาวน์โหลด upstream ซ้ำ)
- **Fix เล็กสุด:**
  1. ยก `provider_error` ออกจากเงื่อนไขที่เขียน `failed_terminal` ให้เขียน `unknown` (เมื่อมี `run_id`) เพื่อให้ resume path ตรวจสถานะและ stop
  2. ถ้า `create_run` ล้มเหลวโดยยังไม่มี `run_id` ให้คง attempt เดิมและใช้ key เดิม (idempotent) ห้ามเพิ่ม attempt
  3. เอา `"unknown"` ออกจาก `TERMINAL_FAIL`
- **หมายเหตุ:** ไม่มีเทสต์ใดครอบเส้นทางนี้ มีเพียง `test_attempt_key_and_budget` (`incomplete_run` เท่านั้น) และ `test_gateway_timeout`

### F3 (P2). Source allowlist ถูกหลอกด้วย backslash ใน authority (parser differential) พิสูจน์ด้วยการรันจริง

- **ที่:** `policy.py:116-135` (`_https_syntax`, `urlparse(...).hostname`) และ `policy.py:193-` (`allow_source_url`)
- **ยืนยันด้วยการรัน** `allow_source_url` ที่ head นี้:
  - `https://evil.com\.nvidia.com/x` → `(True, 'ok')`
  - `https://evil.com;.nvidia.com/x` → `(True, 'ok')`
  - `https://evil.com%2f.nvidia.com/x` → `(True, 'ok')`
  - `urlparse` ของ Python เห็น host เป็น `evil.com\.nvidia.com` ซึ่งลงท้ายด้วย `.nvidia.com` จึงผ่าน
  - URL parser แบบ WHATWG (เบราว์เซอร์) ตีความ `\` เป็น `/` สำหรับ scheme `https` และเปิดไปที่ `evil.com`
  - ทั้งสามสตริงผ่าน `SOURCE_URL_RE` (ASCII ที่พิมพ์ได้) และ round-trip (ไม่มีการแตกบรรทัด) จึงถูก render เป็น URL ที่ "validated"
- **Impact:** URL ปลายทางที่ผู้โจมตีเลือก (ผ่าน prompt injection จากหน้าเว็บ) เข้าไปอยู่ใน digest ที่ news-reaction และ RAG context อ่าน โดยผ่าน allowlist
  - นี่เป็นช่องประเภทเดียวกับ P2-1
  - ผลจริงขึ้นอยู่กับว่า consumer ปลายทางเปิดหรือคลิก URL หรือไม่ ซึ่งไม่ได้ตรวจในรีวิวนี้
- **Fix เล็กสุด:** หลัง parse ให้บังคับ hostname grammar แบบเข้ม
  - `re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+", host)`
  - ปฏิเสธ `\`, `%` และ `;` ใน authority
  - เพิ่ม regression ที่ใช้ URL ทั้งสามตัวข้างบน

### F4 (P2). Persisted-config handling ใน `init-hermes-plugins.sh` เป็น text-regex ที่เสี่ยงทำให้ restart ล้ม และไม่ตรวจเชิงบวก

- **ที่:** `init-hermes-plugins.sh`, ฟังก์ชัน `strip_skills_toolset` (heredoc Python)
- **ปัญหา A (regression ตอน startup ซึ่งยังไม่ยืนยัน):** `re.search(r"skills\s*:", text)` ไม่ผูกกับต้นบรรทัด
  - ถ้า `config.yaml` มีคีย์ `skills:` ที่ใดก็ตาม (รวม mapping ที่ Hermes เขียนเองหลัง `hermes plugins enable` ถ้ามี) สคริปต์จะ `exit 1`
  - เมื่อรวมกับ `set -eu` คอนเทนเนอร์จะไม่ขึ้นหลังรีสตาร์ท
  - **ผมไม่ได้พิสูจน์ว่า Hermes เขียน `skills:` ลง config.yaml** จึงจัดเป็นความเสี่ยงที่ยังไม่ยืนยัน ไม่ใช่ข้อเท็จจริง
  - ไม่มีเทสต์ใดรัน strip logic กับ config ที่ Hermes เขียนเอง (`test_hermes_compose.py` ตรวจแค่ว่าสตริง `skills` ปรากฏในสคริปต์)
- **ปัญหา B (ช่องโหว่การตรวจ):**
  - รูปแบบ flow list `api_server: [web, skills]` ไม่ถูกตรวจ และไม่ถูก refuse
  - config ที่ไม่มี `disabled_toolsets` หรือ api_server ที่มี `terminal` ผ่านไปเงียบ ๆ
  - ไม่มี positive validation ว่า `platform_toolsets.api_server` เท่ากับ `[web]` ตามที่ข้อ 4 ของ handoff ขอ ("validate/refuse unsafe stale config")
- **Fix เล็กสุด:**
  1. ย้ายตรรกะนี้ออกมาเป็นสคริปต์ Python ใน repo ที่ unit test ได้
  2. ใช้ `yaml.safe_load` แบบอ่านอย่างเดียวเพื่อ validate ว่า `platform_toolsets.api_server`/`cli` เป็น allowlist `{web}` และ refuse เมื่อไม่ตรง
  3. ใช้การแก้บรรทัดเฉพาะ block list ที่เป็น `skills` เท่านั้น และเลิก refuse เพียงเพราะเจอคีย์ `skills:`
  4. เพิ่มเทสต์กับ fixture config หลายรูปแบบ (block, flow, nested `skills:` mapping)

### F5 (P3). การยืนยันเนื้อหา plugin ยังเทียบกับ stamp ไม่ใช่กับ tree ที่ติดตั้งจริง

- **ที่:** `init-hermes-plugins.sh:26-31`
- **ปัญหา:** `VENDOR_HASH` คำนวณจาก vendor ที่เป็น read-only แล้วเทียบกับไฟล์ `.mcp-serve.treehash` ซึ่งอยู่ใน `HERMES_HOME/plugins` ที่ `hermes` เขียนได้ ไม่ได้ hash tree ที่ติดตั้งจริง
  - plugin ที่ถูกแก้ภายใต้ stamp เดิมจะไม่ถูกคืนค่า
- **ที่แก้แล้ว:** probe รันเป็น `hermes` แล้ว (เหตุผลหลักของ finding เดิมที่ root import โค้ดที่เขียนได้ แก้ได้จริง) ผลกระทบจึงลดเหลือ persistence ใน uid เดียวกับ gateway
- **คงเหลือ:** `hermes plugins enable` (`:139`) ยังรันเป็น root หลัง `chown` ให้ hermes ถ้าบังคับให้เป็น hermes ได้ควรทำ
- **Fix:** `CURRENT=$(tree_hash "$TARGET")` เทียบกับ `VENDOR_HASH` โดยไม่ต้องพึ่ง stamp

### F6 (P3). หลักฐานทดสอบของ lifecycle และ recovery ยังบางกว่าที่ handoff ระบุ

- **ไม่มี:** เทสต์ cross-process จริง (มีเพียง `test_concurrent_publish_once` ที่ใช้ thread) และเทสต์ crash-boundary ที่สร้างสถานะแล้วรีสตาร์ท
- **ไม่มี:** กรณีลบของ `adopt_existing_digest` (ไฟล์ถูกตัดทอน, hash ไม่ตรง, ไม่มี provenance, sidecar ของ slot อื่น)
- **อ่อน:** `test_adopt_existing_digest_without_research` จบด้วย `record is None or ...` ซึ่งเป็นเงื่อนไขที่แทบผ่านเสมอ
- **ไม่มีเทสต์ที่เรียก `handle_ingest` สำหรับ:** resume หลัง restart, `unknown_run` ที่บล็อก run ใหม่, timeout แล้ว stop, และ provider_error กลาง poll
- **ไม่มี:** เทสต์ผู้อ่านพร้อมกันของ `_link_create_if_absent` (มีแค่ assert ว่า target ไม่เกิด)
- **ข้อดี:** ตัวโค้ดเอง (ดูตารางข้างล่าง) น่าเชื่อถือจากการอ่าน

### F7 (P3). Isolation script ยังเป็น opt-in และพิสูจน์น้อยกว่าที่เขียนไว้

- **ที่:** `scripts/hermes-isolation-check.sh:132`, `:177`, `:200-206`
- **ปัญหา:**
  - bypass ตรงทดสอบจาก `hermes-ingest` เท่านั้น ไม่ได้ทดสอบจากคอนเทนเนอร์ `hermes` ซึ่งเป็นตัวที่มี web tools
  - public-through-proxy ยอมรับ `502` เป็นผ่านจึงไม่พิสูจน์การเชื่อมต่อสำเร็จ
  - ไม่มี private-target อื่นนอกจาก `127.0.0.1` (ไม่ได้ลอง RFC1918, metadata, host gateway)
  - UID check ผ่านเมื่อมี process ใดตรง pattern เป็น uid 10000 ไม่ได้ยืนยันว่าไม่มี gateway process ที่เป็น root
  - positive allowlist ของ MCP เป็นแค่ `WARN` ไม่ใช่การ fail
  - ไม่มีการทดสอบ capability ของ agent ฝั่ง `/v1/runs` ในรันไทม์ มีแค่ `grep` ใน config
- **ไม่ได้รันใน CI และผมไม่ได้รัน** จึงเป็นหลักฐาน "เขียนไว้แล้ว" ไม่ใช่ "พิสูจน์แล้ว"

### F8 (P3). เศษเล็ก ๆ ที่เหลือ

- `egress.py`: timeout 30 วินาทีเป็นต่อการอ่านหนึ่งครั้ง ไม่ใช่เพดานรวม ไคลเอนต์ที่ส่งช้า ๆ ยังถือ thread ได้นานภายใต้ `pids_limit: 64` และเข้าถึงได้จากคอนเทนเนอร์ hermes เท่านั้น
- `digest.py:123` `assert_smoke_confined` ใช้ substring `"pilot-digests" in path` ควรเทียบชื่อ directory สุดท้าย
- `digest.py:432` `int(prov.get("byte_length") or -1)` ถ้า sidecar เสียเป็น `TypeError` จะไม่ถูกจับโดย `except ValueError` ใน `app.py`
- ไม่มีการบันทึกเวลาเริ่ม run ใน slot record ถ้า process ตายกลางทาง run ที่ค้างจะไม่ถูก stop ตาม deadline ของ resume path (ถูกจำกัดโดย `max_turns: 24` ฝั่ง upstream)
- ถ้า validation ล้มหลัง resume `completed` run (`app.py` resume branch) จะตอบ 502 โดยไม่เขียน `failed_terminal` slot จึงค้างจน slot หมดอายุ (fail closed ไม่เสียเงินเพิ่ม แต่ไม่สอดคล้องกับเส้นทางปกติ)
- รูปแบบ `printf '%q'` ใน fallback `su` ของ `run_as_hermes` ไม่ใช่ POSIX (เกิดเฉพาะเมื่อไม่มี `s6-setuidgid`)

## 3. ตารางปิด finding เดิม

| รายการ | สถานะ | หลักฐาน |
|---|---|---|
| **P1-1** DNS ใน adapter | **แก้แล้วเชิงโค้ด** | `allow_source_url` เป็น syntax+allowlist ไม่เรียก resolver (`policy.py:193-`); DNS/IP เหลือเฉพาะ `allow_connect_target` ที่ proxy; `test_source_validation_never_calls_resolver` (monkeypatch resolver ให้ raise) และ `test_handle_ingest_success_and_replay` ผ่านเส้นทาง non-empty โดยไม่ต้องใช้ DNS. docs บันทึกว่าผู้ทำทดลอง 2026-11-27 พบ `gaierror` จาก adapter บน internal network (ผมไม่ได้ทำซ้ำเอง สมมติฐานเดิมของผม "มีหลักฐานจากผู้ทำ แต่ยังไม่ได้ยืนยันโดยผม"). **หมายเหตุ:** F3 คือช่องที่เหลือในการ validate แบบ syntax-only |
| **P2-1** parser injection | **แก้แล้ว** (ยกเว้นช่อง F3) | `CONTROL_RE` ครอบ `\x00-\x1f`, `\x7f-\x9f`, `\u2028/9` ทุกฟิลด์ (`digest.py` `_reject_controls`); URL ต้องเป็น `[\x21-\x7e]+` แบบ fullmatch; `title_delimiter`, `comment_looks_like_url`, `comment_footer_forbidden`; `assert_round_trip` ตรวจจำนวน title และ URL กับ `parse_digest_text` จริงที่ runtime; `test_url_newline_injection_rejected` ครอบ 3 กรณี (ตรวจ item count ผ่าน round-trip ที่ runtime ไม่มีเทสต์เฉพาะ) |
| **P2-2** lifecycle | **แก้บางส่วน** | มี: key `-a{n}` กำหนดแน่นอน (idempotent ข้าม crash ก่อน persist), `MAX_ATTEMPTS=2`, persist `run_id` ผ่าน `on_created`, stop+verify ที่ deadline (`gateway.py` `wait_for_run`), `unknown`/`running` บล็อก run ใหม่, lock ข้าม process, completed replay ไม่เสียเงิน. **ยังขาด:** F1, F2, F6 |
| **P2-3** skill_manage / capability | **แก้บางส่วน** | `config.yaml.template` ตัด `skills` ออกจาก `api_server`/`cli` เหลือ `web`; isolation script ห้าม `skill_manage|cron`; MCP `--tools-only` ยังอ่านอย่างเดียว. **ยังขาด:** F4 (persisted config), F7 (ไม่มีการพิสูจน์ toolset ของ agent ฝั่ง HTTP ที่ runtime) |
| **P2-4** link fallback | **แก้แล้ว** | `_link_create_if_absent` (`digest.py:397`) `raise` บน non-win32 เมื่อ `os.link` ล้ม (ไม่สร้างไฟล์สุดท้ายก่อนเขียนครบ); fallback Windows ใช้ staging `.*.stg` ที่ไม่ใช่ `*.md`; tmp `chmod 0644` ก่อน link; `test_link_fail_closed_no_partial_target` (ไม่มีเทสต์ผู้อ่านพร้อมกัน ดู F6). TOCTOU ของ fallback Windows ยอมรับได้เพราะไม่ใช่ production |
| **P2-5** publication-before-record | **แก้บางส่วน** | `adopt_existing_digest` (`digest.py:432`) เรียกก่อน research (`app.py:145`), ต้องมี sidecar ที่ slot/filename/sha256/length ตรง, footer, parse ได้, ใช้ mtime ของไฟล์โดยไม่เขียนไฟล์ใหม่, ล้มแล้ว 409 fail closed. **ยังขาด:** เทสต์ crash/cross-process และเทสต์ปฏิเสธ (F6) |
| **P3-1** proxy/IP | **แก้แล้ว** (ข้อจำกัด F8) | idle 900 วินาที > deadline 600, header 30 วินาที/บรรทัด + จำกัด 64 บรรทัด, `_unwrap_ip`, `is_global`, 6to4/NAT64 deny; `test_ipv4_mapped_blocked` |
| **P3-2** isolation | **เขียนแล้ว ยังไม่พิสูจน์** | ดู F7 |
| **P3-3** file mode | **แก้แล้ว** | `chmod 0o644` ก่อน link; state/provenance `0600` |
| **P3-4** plugin trust | **แก้บางส่วน** | probe รันเป็น hermes; ใช้ tree hash; แต่ดู F5 |
| **P3-5** chown race | **แก้แล้ว** | `vps-deploy.sh:41-50` ยกเว้น `data/hermes/gateway` จาก chown แบบ recursive ของ Jarvise UID (ตรวจจากข้อความ ไม่ได้รัน deploy) |
| **P3-6** renderer | **แก้แล้ว** | ไม่พิมพ์ `publish:workflow`, `json.dumps` escape, `mktemp -d` + mode 0600/0700; เทสต์เป็น static text |
| **P3-7** producer env | **แก้แล้ว** | `docker-compose.yml:167`; `ops_watch.py:35` ใช้ `(... or "")` ค่าว่างจึงเป็น default เดิม |
| **P3-8** smoke | **แก้แล้ว** (nit F8) | `assert_smoke_confined` เรียกใน `handle_ingest`; `test_smoke_refuses_non_pilot_dir` |
| **P3-9** MCP wrapper | **แก้ตามข้อความ** | `--profile hermes` ใน `hermes-mcp-stdio.ps1`; เทสต์เป็น static และยังไม่ได้รันกับ compose จริง |
| **P3-10** source/budget/image | **แก้แล้ว** | docs ระบุ secondary outlets, `google.com`, งบ OpenRouter ร่วม, เลิกใช้ `HERMES_IMAGE` ที่ไม่ได้ใช้ |
| **P3-11** fixture | **แก้แล้ว** | ติดป้าย source-derived, ตัด `finish_reason`, เพิ่ม `route_source` |

## 4. การตรวจ regression และขอบเขต

- Production default ยังเป็น OpenClaw (`JARVISE_DIGEST_PRODUCER` ว่าง → openclaw) การเปลี่ยนแปลงทั้งหมดอยู่ในเส้นทาง Hermes ที่ opt-in (profile `hermes`)
- diff ไม่แตะโมดูล trading/analyzer/ledger ที่ถูกล็อก
- ผู้ทำไม่ได้ลบการแก้ R1–R8 เดิม
- ความเสี่ยง regression ใหม่ที่พบ: F1 (R8 หลุดบนเส้นทาง recovery), F2 (ทำลายความสัมพันธ์ "terminal-only retry" ที่เพิ่งเพิ่มเข้ามา) และ F4A (startup ที่ยังไม่ยืนยัน)
- **ยังไม่รัน:** unit tests, ruff, mypy, isolation script, การเริ่ม Hermes จริง, `tools/list` จริง, การทดสอบ `docker compose --profile` กับ MCP wrapper และ stop/restart จริง

## 5. ขอบเขตของ verdict

Verdict นี้ครอบเฉพาะ Stage A แบบ dormant เท่านั้น ต่อให้ APPROVE ก็ไม่ใช่การอนุมัติ Stage C, secrets, การเริ่ม profile, การเปลี่ยน shadow-study, canonical cutover, merge หรือ deployment ประตูเหล่านั้นยังเปิดเหมือนเดิม

สิ่งที่ยัง **ไม่ใช่ข้อบกพร่องของโค้ด** แต่เป็นประตูของ owner: secrets, RAM ว่างข้าง OpenClaw, การตัดสินใจ shadow window, การรัน isolation script จริง และคำสั่ง Stage C/fdpy

ของเดิมใน F1–F4 ที่ต้องแก้ก่อนปิด: F1 (R8 บน resume), F2 (`provider_error` ≠ terminal), F3 (backslash ใน host), F4 (validate config ที่ persist เชิงบวกและไม่ทำให้ restart ล้ม) ส่วน F5–F8 แก้ในรอบเดียวกันได้แต่ไม่บล็อก

REQUEST CHANGES
