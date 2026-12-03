import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { Button } from "@/components/ui/button";
import {
  adminPollMs,
  refreshOnVisible,
  RefreshGate,
  ADMIN_TABS,
  accountBanner,
  buildCommand,
  commandStatusLabel,
  countdownLabel,
  defaultAdminTab,
  fmtAge,
  fmtBangkok,
  fmtNav,
  fmtUnits,
  fmtUsdt,
  isGatedCommand,
  partnerMoney,
  sectionLabel,
  showInitAction,
  stateMark,
  verifyLabel,
  warningBanner,
  type AdminClosedRow,
  type AdminCommandBody,
  type AdminDueRow,
  type AdminKycRow,
  type AdminOverview,
  type AdminTabId,
  type AdminVerify,
  type AdminWebCommand,
} from "@/lib/adminPartner";
import { cn } from "@/lib/utils";

type Load =
  | { tab: "overview"; data: AdminOverview }
  | { tab: "due"; data: AdminDueRow[] }
  | { tab: "closed"; data: AdminClosedRow[] }
  | { tab: "kyc"; data: AdminKycRow[] }
  | { tab: "verify"; data: AdminVerify };

type Draft =
  | { kind: "add"; name: string }
  | { kind: "owner"; side: "dep" | "wd"; amount: string; tran_id: string }
  | { kind: "init" }
  | { kind: "dep"; name: string; amount: string }
  | { kind: "cost"; name: string; new_cost: string; reason: string }
  | { kind: "invite" | "unbind" | "cv" | "wd" | "close"; name: string }
  | {
      kind: "paid";
      target: string;
      sold: string;
      rate: string;
      trade: string;
      net: string;
      chain: string;
      wd: string;
      bank: string;
      slip: string;
      sale: string;
      note: string;
    }
  | {
      kind: "fix";
      target: string;
      reason: string;
      sold: string;
      rate: string;
      trade: string;
      net: string;
      chain: string;
      wd: string;
      bank: string;
      slip: string;
      sale: string;
    }
  | { kind: "carry"; name: string; amount: string; rate: string; reason: string };

const TITLE: Record<Draft["kind"], string> = {
  add: "เพิ่มพาร์ทเนอร์",
  owner: "owner ฝาก/ถอน",
  init: "ตั้งต้นครั้งแรก",
  dep: "บันทึกฝาก",
  cost: "ปรับทุน",
  invite: "ออกลิงก์เชิญ",
  unbind: "ยกเลิกการผูก",
  cv: "ทบกำไร",
  wd: "ถอนกำไร",
  close: "ปิดพอร์ต",
  paid: "บันทึกโอนเงินบาท",
  fix: "แก้ไขรายการเงินบาท",
  carry: "ชำระเศษ",
};

function blankPaid(target: string): Extract<Draft, { kind: "paid" }> {
  return {
    kind: "paid",
    target,
    sold: "",
    rate: "",
    trade: "",
    net: "",
    chain: "",
    wd: "",
    bank: "",
    slip: "",
    sale: "",
    note: "",
  };
}

function blankFix(target: string): Extract<Draft, { kind: "fix" }> {
  return {
    kind: "fix",
    target,
    reason: "",
    sold: "",
    rate: "",
    trade: "",
    net: "",
    chain: "",
    wd: "",
    bank: "",
    slip: "",
    sale: "",
  };
}

function toBody(draft: Draft): AdminCommandBody {
  switch (draft.kind) {
    case "init":
      return { cmd: "init" };
    case "add":
      return { cmd: "add", name: draft.name.trim() };
    case "owner":
      return { cmd: "owner", side: draft.side, amount: draft.amount.trim(), tran_id: draft.tran_id };
    case "dep":
      return { cmd: "dep", name: draft.name, amount: draft.amount.trim() };
    case "cost":
      return { cmd: "cost", name: draft.name, new_cost: draft.new_cost.trim(), reason: draft.reason.trim() };
    case "invite":
    case "unbind":
    case "cv":
    case "wd":
    case "close":
      return { cmd: draft.kind, name: draft.name };
    case "paid":
      return {
        cmd: "paid",
        target: draft.target.trim(),
        sold: draft.sold,
        rate: draft.rate,
        trade: draft.trade,
        net: draft.net,
        chain: draft.chain,
        wd: draft.wd,
        bank: draft.bank,
        slip: draft.slip,
        sale: draft.sale,
        note: draft.note,
      };
    case "fix":
      return {
        cmd: "fix",
        target: draft.target.trim(),
        reason: draft.reason,
        sold: draft.sold,
        rate: draft.rate,
        trade: draft.trade,
        net: draft.net,
        chain: draft.chain,
        wd: draft.wd,
        bank: draft.bank,
        slip: draft.slip,
        sale: draft.sale,
      };
    case "carry":
      return {
        cmd: "carry",
        name: draft.name,
        amount: draft.amount.trim(),
        rate: draft.rate.trim(),
        reason: draft.reason.trim(),
      };
    default: {
      const _never: never = draft;
      return _never;
    }
  }
}

function reasonReady(draft: Draft): boolean {
  if (draft.kind === "cost" || draft.kind === "fix" || draft.kind === "carry") {
    return draft.reason.trim().length >= 10;
  }
  if (draft.kind === "paid") return draft.note.trim().length === 0 || draft.note.trim().length >= 10;
  return true;
}

function requiredReady(draft: Draft): boolean {
  switch (draft.kind) {
    case "init":
    case "invite":
    case "unbind":
    case "cv":
    case "wd":
    case "close":
      return true;
    case "add":
      return draft.name.trim().length > 0;
    case "dep":
      return draft.amount.trim().length > 0;
    case "cost":
      return draft.new_cost.trim().length > 0;
    case "owner":
      return draft.amount.trim().length > 0;
    case "paid":
      return [draft.target, draft.sold, draft.rate, draft.trade, draft.net].every((value) => value.trim().length > 0);
    case "fix":
      return draft.target.trim().length > 0;
    case "carry":
      return draft.amount.trim().length > 0 && draft.rate.trim().length > 0;
    default: {
      const _never: never = draft;
      return _never;
    }
  }
}

export function AdminPage() {
  const [tab, setTab] = useState<AdminTabId>(() =>
    typeof window === "undefined" ? "overview" : defaultAdminTab(window.location.hash),
  );
  const [load, setLoad] = useState<Load | null>(null);
  const [commands, setCommands] = useState<AdminWebCommand[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [expiresAt, setExpiresAt] = useState<number | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const [busy, setBusy] = useState(false);
  const activeTab = useRef<AdminTabId>(tab);
  const gate = useRef(new RefreshGate());
  const lastOverviewAt = useRef<number | null>(null);

  const refresh = useCallback(async (active: AdminTabId) => {
    // Only the newest refresh for the tab on screen may write state: a late answer for a tab the
    // owner already left, or an older overlapping poll, must not overwrite newer data.
    const token = gate.current.begin(active, activeTab.current);
    if (token == null) return;
    const stale = () => !gate.current.isCurrent(token, active, activeTab.current);
    // Stamp at start: a failing overview still ran the server-side audit.
    if (active === "overview") lastOverviewAt.current = Date.now();
    setLoading(true);
    try {
      const commandRows = api.adminPartnerCommands();
      if (active === "overview") {
        const [data, listed] = await Promise.all([api.adminPartnerOverview(), commandRows]);
        if (stale()) return;
        setLoad({ tab: "overview", data });
        setCommands(listed.rows);
      } else if (active === "due") {
        const [data, listed] = await Promise.all([api.adminPartnerDue(), commandRows]);
        if (stale()) return;
        setLoad({ tab: "due", data: data.rows });
        setCommands(listed.rows);
      } else if (active === "closed") {
        const [data, listed] = await Promise.all([api.adminPartnerClosed(), commandRows]);
        if (stale()) return;
        setLoad({ tab: "closed", data: data.rows });
        setCommands(listed.rows);
      } else if (active === "kyc") {
        const [data, listed] = await Promise.all([api.adminPartnerKyc(), commandRows]);
        if (stale()) return;
        setLoad({ tab: "kyc", data: data.rows });
        setCommands(listed.rows);
      } else {
        const [data, listed] = await Promise.all([api.adminPartnerVerify(), commandRows]);
        if (stale()) return;
        setLoad({ tab: "verify", data });
        setCommands(listed.rows);
      }
      setError(null);
    } catch (err) {
      if (stale()) return;
      setError(err instanceof Error ? err.message : "อ่านข้อมูลไม่ได้");
    } finally {
      if (!stale()) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const onHash = () => setTab(defaultAdminTab(window.location.hash));
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  useEffect(() => {
    activeTab.current = tab;
    void refresh(tab);
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void refresh(tab);
    }, adminPollMs(tab));
    const onVisible = () => {
      if (document.visibilityState !== "visible") return;
      if (refreshOnVisible(tab, lastOverviewAt.current, Date.now())) void refresh(tab);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [refresh, tab]);

  useEffect(() => {
    if (expiresAt == null) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [expiresAt]);

  function choose(next: AdminTabId) {
    const url = `${window.location.pathname}${window.location.search}#${next}`;
    window.history.replaceState(null, "", url);
    setTab(next);
  }

  async function submit() {
    if (!draft || busy || !requiredReady(draft) || !reasonReady(draft)) return;
    setBusy(true);
    try {
      const body = buildCommand(toBody(draft));
      const result = await api.adminPartnerCommand(body);
      if (!result.ok) {
        setNotice(result.message_th || "ทำไม่สำเร็จ");
        setExpiresAt(null);
        return;
      }
      setNotice("ส่งไปยืนยันใน Telegram แล้ว");
      setExpiresAt(
        result.status === "awaiting_telegram_confirm" && result.expires_at_ms != null ? result.expires_at_ms : null,
      );
      setDraft(null);
      void refresh(activeTab.current);
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "ทำไม่สำเร็จ");
      setExpiresAt(null);
    } finally {
      setBusy(false);
    }
  }

  async function resend(requestId: string) {
    setBusy(true);
    try {
      const result = await api.adminPartnerResend(requestId);
      setNotice(result.ok ? "ส่งไปยืนยันใน Telegram แล้ว" : result.message_th || "ทำไม่สำเร็จ");
      setExpiresAt(null);
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "ทำไม่สำเร็จ");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mx-auto flex max-w-5xl flex-col gap-4">
      <header>
        <h1 className="text-lg font-semibold text-[var(--color-foreground)]">พาร์ทเนอร์</h1>
        <p className="text-sm text-[var(--color-muted)]">ทุกการบันทึกต้องกดยืนยันใน Telegram</p>
      </header>

      <div className="rounded-xl border border-[var(--color-border)] bg-[var(--color-card)] p-1.5">
        <div className="flex items-center gap-1.5 overflow-x-auto">
          {ADMIN_TABS.map((item) => (
            <button
              key={item.id}
              type="button"
              onClick={() => choose(item.id)}
              className={cn(
                "shrink-0 rounded-lg px-3 py-2 text-xs font-medium",
                tab === item.id
                  ? "border border-[var(--color-border)] bg-[var(--color-sidebar)] font-semibold text-[var(--color-foreground)]"
                  : "text-[var(--color-muted)]",
              )}
            >
              {item.label}
            </button>
          ))}
        </div>
      </div>

      {notice ? (
        <p className="rounded-lg border border-[var(--color-border)] px-3 py-2 text-sm">
          {notice}
          {expiresAt != null ? ` · เหลือ ${countdownLabel(expiresAt, now)}` : ""}
        </p>
      ) : null}
      {error ? (
        <p className="rounded-lg border border-[var(--color-danger)]/40 bg-[var(--color-danger)]/10 px-3 py-2 text-sm text-[var(--color-danger)]">
          {error}
        </p>
      ) : null}
      {loading && load?.tab !== tab ? <p className="text-sm text-[var(--color-muted)]">กำลังโหลด…</p> : null}
      {tab === "overview" && load?.tab === "overview" ? (
        <Overview data={load.data} onDraft={setDraft} />
      ) : null}
      {tab === "due" && load?.tab === "due" ? (
        <Due rows={load.data} busy={busy} onDraft={setDraft} onResend={(id) => void resend(id)} />
      ) : null}
      {tab === "closed" && load?.tab === "closed" ? <Closed rows={load.data} /> : null}
      {tab === "kyc" && load?.tab === "kyc" ? <Kyc rows={load.data} /> : null}
      {tab === "verify" && load?.tab === "verify" ? <Verify data={load.data} /> : null}
      <CommandList rows={commands} />
      {draft ? (
        <CommandDialog
          draft={draft}
          busy={busy}
          onChange={setDraft}
          onClose={() => setDraft(null)}
          onSubmit={() => void submit()}
        />
      ) : null}
    </div>
  );
}

function Banner({ text, tone }: { text: string; tone: "danger" | "warn" }) {
  const color = tone === "danger" ? "var(--color-danger)" : "var(--color-warn, #c9a227)";
  return (
    <p className="rounded-lg border px-3 py-2 text-sm" style={{ borderColor: color, color }}>
      {text}
    </p>
  );
}

function Overview({ data, onDraft }: { data: AdminOverview; onDraft: (draft: Draft) => void }) {
  const failed = accountBanner(data);
  const warning = warningBanner(data);
  const showMoney = data.show_valuation && data.account_ok;
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap gap-2">
        <Button type="button" size="sm" variant="outline" onClick={() => onDraft({ kind: "add", name: "" })}>
          เพิ่มพาร์ทเนอร์
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          onClick={() => onDraft({ kind: "owner", side: "dep", amount: "", tran_id: "" })}
        >
          owner ฝาก/ถอน
        </Button>
        {showInitAction(data.initialized) ? (
          <Button type="button" size="sm" onClick={() => onDraft({ kind: "init" })}>
            ตั้งต้น
          </Button>
        ) : null}
      </div>
      <p className="font-mono text-sm text-[var(--color-muted)]">พอร์ตร่วม · {data.stamp}</p>
      {failed ? <Banner text={failed} tone="danger" /> : null}
      {warning ? <Banner text={warning} tone="warn" /> : null}
      {!data.initialized ? <p className="text-sm">ยังไม่ได้ตั้งต้น</p> : null}
      {data.account_ok ? (
        <div className="grid grid-cols-2 gap-2 md:grid-cols-4">
          <Stat label="มูลค่าพอร์ต" value={`${fmtUsdt(data.value)} USDT`} />
          <Stat label="wallet" value={fmtUsdt(data.wallet)} />
          <Stat label="ยังไม่ปิด" value={fmtUsdt(data.unrealized)} />
          <Stat label="โพซิชันเปิด" value={String(data.open_positions ?? "—")} />
          <Stat label="ค้างจ่าย" value={data.due == null ? "—" : fmtUsdt(data.due)} />
          <Stat label="หน่วยรวม" value={fmtUnits(data.units)} />
          <Stat label="NAV / หน่วย" value={data.nav == null ? "—" : fmtNav(data.nav)} />
          <Stat label="ปิดแล้ว" value={String(data.closed_count)} />
        </div>
      ) : data.initialized ? (
        <div className="grid grid-cols-2 gap-2">
          <Stat label="หน่วยรวม" value={fmtUnits(data.units)} />
          <Stat label="ค้างจ่าย" value={data.due == null ? "—" : fmtUsdt(data.due)} />
        </div>
      ) : null}
      <div className="flex flex-col gap-2">
        {data.partners.map((row) => (
          <article
            key={row.id}
            className="rounded-xl border border-[var(--color-border)] bg-[var(--color-card)] p-3"
          >
            <h2 className="text-sm font-semibold">
              {row.name}
              {row.bound ? <span className="ml-2 text-xs font-normal text-[var(--color-muted)]">TG</span> : null}
            </h2>
            <p className="mt-1 text-xs text-[var(--color-muted)]">
              เข้าร่วม {fmtBangkok(row.joined_ms)} · หน่วย {fmtUnits(row.units)} · ส่วนแบ่ง {row.share} · ทุน{" "}
              {fmtUsdt(row.cost)}
            </p>
            <p className="mt-1 text-sm">
              {stateMark(showMoney ? row.state : null)} มูลค่า {partnerMoney(row.value, showMoney)} · กำไร{" "}
              {partnerMoney(row.profit, showMoney)} · ค่าธรรมเนียมถ้าปิด {partnerMoney(row.fee_if_closed, showMoney)}
            </p>
            <div className="mt-2 flex flex-wrap gap-2">
              <Button type="button" size="sm" variant="outline" onClick={() => onDraft({ kind: "dep", name: row.name, amount: "" })}>
                ฝาก
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => onDraft({ kind: "cost", name: row.name, new_cost: "", reason: "" })}
              >
                ปรับทุน
              </Button>
              <Button type="button" size="sm" variant="outline" onClick={() => onDraft({ kind: "invite", name: row.name })}>
                เชิญ
              </Button>
              <Button type="button" size="sm" variant="outline" onClick={() => onDraft({ kind: "unbind", name: row.name })}>
                ยกเลิกผูก
              </Button>
              <Button type="button" size="sm" variant="outline" onClick={() => onDraft({ kind: "cv", name: row.name })}>
                ทบกำไร
              </Button>
              <Button type="button" size="sm" variant="outline" onClick={() => onDraft({ kind: "wd", name: row.name })}>
                ถอนกำไร
              </Button>
              <Button type="button" size="sm" variant="outline" onClick={() => onDraft({ kind: "close", name: row.name })}>
                ปิดพอร์ต
              </Button>
            </div>
          </article>
        ))}
      </div>
      <p className="text-xs text-[var(--color-muted)]">
        รายการค้าง {data.pending_count}
        {data.awaiting_thb > 0 ? ` · รอบันทึกเงินบาท ${data.awaiting_thb}` : ""}
        {data.verify_ok ? " · สมุดตรงกัน" : ` · สมุดไม่ตรง ${data.verify_mismatch_count}`}
      </p>
    </div>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-lg border border-[var(--color-border)] px-3 py-2">
      <div className="text-[11px] text-[var(--color-muted)]">{label}</div>
      <div className="font-mono text-sm">{value}</div>
    </div>
  );
}

function Due({
  rows,
  busy,
  onDraft,
  onResend,
}: {
  rows: AdminDueRow[];
  busy: boolean;
  onDraft: (draft: Draft) => void;
  onResend: (requestId: string) => void;
}) {
  if (rows.length === 0) return <p className="text-sm text-[var(--color-muted)]">ไม่มีรายการค้าง</p>;
  return (
    <div className="flex flex-col gap-2">
      {rows.map((row, index) => (
        <article
          key={`${row.section}-${row.name}-${row.request_id ?? index}`}
          className="rounded-xl border border-[var(--color-border)] bg-[var(--color-card)] p-3"
        >
          <p className="text-xs text-[var(--color-muted)]">{sectionLabel(row.section)}</p>
          <h2 className="text-sm font-semibold">
            {row.name} · {row.kind_label}
          </h2>
          <p className="mt-1 font-mono text-sm">{row.amount == null ? "—" : `${fmtUsdt(row.amount)} USDT`}</p>
          <p className="text-xs text-[var(--color-muted)]">
            อายุ {fmtAge(row.age_ms)}
            {row.expires_at_ms != null ? ` · หมดอายุ ${fmtBangkok(row.expires_at_ms)}` : ""}
          </p>
          <div className="mt-2 flex flex-wrap gap-2">
            {row.section === "due" && row.request_id ? (
              <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => onResend(row.request_id ?? "")}>
                ส่งปุ่ม 📤 อีกครั้ง
              </Button>
            ) : null}
            {row.section === "awaiting" ? (
              <>
                <Button type="button" size="sm" variant="outline" onClick={() => onDraft(blankPaid(row.name))}>
                  บันทึกโอนบาท
                </Button>
                <Button type="button" size="sm" variant="outline" onClick={() => onDraft(blankFix(row.name))}>
                  แก้รายการ
                </Button>
              </>
            ) : null}
            {row.section === "carry" ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() =>
                  onDraft({ kind: "carry", name: row.name, amount: row.amount ?? "", rate: "", reason: "" })
                }
              >
                ชำระเศษ
              </Button>
            ) : null}
          </div>
        </article>
      ))}
    </div>
  );
}

function Closed({ rows }: { rows: AdminClosedRow[] }) {
  if (rows.length === 0) return <p className="text-sm text-[var(--color-muted)]">ยังไม่มีพาร์ทเนอร์ที่ปิด</p>;
  return (
    <div className="flex flex-col gap-2">
      {rows.map((row) => (
        <article key={row.id} className="rounded-xl border border-[var(--color-border)] bg-[var(--color-card)] p-3">
          <h2 className="text-sm font-semibold">{row.name}</h2>
          <p className="mt-1 text-sm">
            ปิด {fmtBangkok(row.closed_at_ms)} · {fmtUsdt(row.cash)} USDT
          </p>
          <p className="text-xs text-[var(--color-muted)]">{row.status}</p>
        </article>
      ))}
    </div>
  );
}

function Kyc({ rows }: { rows: AdminKycRow[] }) {
  if (rows.length === 0) return <p className="text-sm text-[var(--color-muted)]">ยังไม่มีพาร์ทเนอร์</p>;
  return (
    <div className="flex flex-col gap-2">
      {rows.map((row) => (
        <article key={row.name} className="rounded-xl border border-[var(--color-border)] bg-[var(--color-card)] p-3">
          <p className="text-sm">{row.label}</p>
          {row.real_name_mask || row.holder_name_mask ? (
            <p className="mt-1 text-xs text-[var(--color-muted)]">
              {row.real_name_mask ?? "—"} · {row.holder_name_mask ?? "—"}
            </p>
          ) : null}
        </article>
      ))}
    </div>
  );
}

function Verify({ data }: { data: AdminVerify }) {
  if (data.ok) return <p className="text-sm">ตรงกัน</p>;
  return (
    <div className="flex flex-col gap-2">
      <p className="text-sm">ไม่ตรง {data.codes.length} รายการ</p>
      <ul className="flex flex-col gap-1">
        {data.codes.map((code, index) => (
          <li key={`${code}-${index}`} className="rounded-lg border border-[var(--color-border)] px-3 py-2 text-sm">
            {verifyLabel(code)}
          </li>
        ))}
      </ul>
    </div>
  );
}

function CommandList({ rows }: { rows: AdminWebCommand[] }) {
  return (
    <section className="flex flex-col gap-2">
      <h2 className="text-sm font-semibold">คำสั่งจากเว็บ</h2>
      {rows.length === 0 ? <p className="text-sm text-[var(--color-muted)]">ยังไม่มีคำสั่งจากเว็บ</p> : null}
      {rows.map((row) => (
        <article key={row.id} className="rounded-lg border border-[var(--color-border)] px-3 py-2 text-sm">
          <p>
            {row.cmd}
            {row.partner_name ? ` · ${row.partner_name}` : ""} · {commandStatusLabel(row.status)}
          </p>
          <p className="text-xs text-[var(--color-muted)]">
            {fmtBangkok(row.created_ms)}
            {row.reason ? ` · ${row.reason}` : ""}
          </p>
        </article>
      ))}
    </section>
  );
}

function Field({
  label,
  value,
  onChange,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <label className="block text-sm">
      <span className="text-[var(--color-muted)]">{label}</span>
      <input
        value={value}
        onChange={(event) => onChange(event.target.value)}
        className="mt-1 w-full rounded-md border border-[var(--color-border)] bg-transparent px-3 py-2"
      />
    </label>
  );
}

function CommandDialog({
  draft,
  busy,
  onChange,
  onClose,
  onSubmit,
}: {
  draft: Draft;
  busy: boolean;
  onChange: (draft: Draft) => void;
  onClose: () => void;
  onSubmit: () => void;
}) {
  const ready = requiredReady(draft) && reasonReady(draft);
  return (
    <div
      className="fixed inset-0 z-[70] flex items-end bg-black/70 backdrop-blur-sm sm:items-center sm:justify-center sm:p-4"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="partner-command-title"
        className="max-h-[90vh] w-full overflow-y-auto rounded-t-2xl border border-[var(--color-border)] bg-[var(--color-card)] p-5 shadow-2xl sm:max-w-md sm:rounded-xl"
        onClick={(event) => event.stopPropagation()}
      >
        <h2 id="partner-command-title" className="text-base font-semibold">
          {TITLE[draft.kind]}
        </h2>
        <p className="mt-1 text-xs text-[var(--color-muted)]">ส่งไปให้กดยืนยันใน Telegram</p>
        <div className="mt-3 flex flex-col gap-3">
          <DialogFields draft={draft} onChange={onChange} />
        </div>
        <div className="mt-4 flex justify-end gap-2">
          <Button type="button" variant="outline" onClick={onClose}>
            ปิด
          </Button>
          <Button type="button" disabled={!ready || busy} onClick={onSubmit}>
            {isGatedCommand(draft.kind) ? "ส่งให้กดยืนยัน" : "ส่งไป Telegram"}
          </Button>
        </div>
      </div>
    </div>
  );
}

function DialogFields({ draft, onChange }: { draft: Draft; onChange: (draft: Draft) => void }) {
  switch (draft.kind) {
    case "init":
    case "invite":
    case "unbind":
    case "cv":
    case "wd":
    case "close":
      return <p className="text-sm">{draft.kind === "init" ? "ตั้งต้นพอร์ตร่วมครั้งแรก" : draft.name}</p>;
    case "add":
      return <Field label="ชื่อ" value={draft.name} onChange={(name) => onChange({ ...draft, name })} />;
    case "dep":
      return <Field label="จำนวน USDT" value={draft.amount} onChange={(amount) => onChange({ ...draft, amount })} />;
    case "cost":
      return (
        <>
          <Field label="ทุนใหม่" value={draft.new_cost} onChange={(new_cost) => onChange({ ...draft, new_cost })} />
          <Field label="เหตุผลอย่างน้อย 10 ตัวอักษร" value={draft.reason} onChange={(reason) => onChange({ ...draft, reason })} />
        </>
      );
    case "owner":
      return (
        <>
          <label className="block text-sm">
            <span className="text-[var(--color-muted)]">ฝากหรือถอน</span>
            <select
              value={draft.side}
              onChange={(event) => onChange({ ...draft, side: event.target.value === "wd" ? "wd" : "dep" })}
              className="mt-1 w-full rounded-md border border-[var(--color-border)] bg-transparent px-3 py-2"
            >
              <option value="dep">ฝาก</option>
              <option value="wd">ถอน</option>
            </select>
          </label>
          <Field label="จำนวน USDT" value={draft.amount} onChange={(amount) => onChange({ ...draft, amount })} />
          <Field label="tranId ถ้ามี" value={draft.tran_id} onChange={(tran_id) => onChange({ ...draft, tran_id })} />
        </>
      );
    case "paid":
      return (
        <>
          <Field label="เป้าหมาย" value={draft.target} onChange={(target) => onChange({ ...draft, target })} />
          <Field label="sold" value={draft.sold} onChange={(sold) => onChange({ ...draft, sold })} />
          <Field label="rate" value={draft.rate} onChange={(rate) => onChange({ ...draft, rate })} />
          <Field label="trade" value={draft.trade} onChange={(trade) => onChange({ ...draft, trade })} />
          <Field label="net" value={draft.net} onChange={(net) => onChange({ ...draft, net })} />
          <Field label="chain" value={draft.chain} onChange={(chain) => onChange({ ...draft, chain })} />
          <Field label="wd" value={draft.wd} onChange={(wd) => onChange({ ...draft, wd })} />
          <Field label="bank" value={draft.bank} onChange={(bank) => onChange({ ...draft, bank })} />
          <Field label="slip" value={draft.slip} onChange={(slip) => onChange({ ...draft, slip })} />
          <Field label="sale" value={draft.sale} onChange={(sale) => onChange({ ...draft, sale })} />
          <Field label="หมายเหตุ" value={draft.note} onChange={(note) => onChange({ ...draft, note })} />
        </>
      );
    case "fix":
      return (
        <>
          <Field label="รหัส" value={draft.target} onChange={(target) => onChange({ ...draft, target })} />
          <Field label="เหตุผลอย่างน้อย 10 ตัวอักษร" value={draft.reason} onChange={(reason) => onChange({ ...draft, reason })} />
          <Field label="sold" value={draft.sold} onChange={(sold) => onChange({ ...draft, sold })} />
          <Field label="rate" value={draft.rate} onChange={(rate) => onChange({ ...draft, rate })} />
          <Field label="net" value={draft.net} onChange={(net) => onChange({ ...draft, net })} />
        </>
      );
    case "carry":
      return (
        <>
          <p className="text-sm">{draft.name}</p>
          <Field label="USDT" value={draft.amount} onChange={(amount) => onChange({ ...draft, amount })} />
          <Field label="บาทต่อ USDT" value={draft.rate} onChange={(rate) => onChange({ ...draft, rate })} />
          <Field label="เหตุผลอย่างน้อย 10 ตัวอักษร" value={draft.reason} onChange={(reason) => onChange({ ...draft, reason })} />
        </>
      );
    default: {
      const _never: never = draft;
      return _never;
    }
  }
}
