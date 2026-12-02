import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import {
  ADMIN_POLL_MS,
  ADMIN_TABS,
  accountBanner,
  defaultAdminTab,
  fmtAge,
  fmtBangkok,
  fmtNav,
  fmtUnits,
  fmtUsdt,
  partnerMoney,
  sectionLabel,
  stateMark,
  verifyLabel,
  warningBanner,
  type AdminClosedRow,
  type AdminDueRow,
  type AdminKycRow,
  type AdminOverview,
  type AdminTabId,
  type AdminVerify,
} from "@/lib/adminPartner";
import { cn } from "@/lib/utils";

type Load =
  | { tab: "overview"; data: AdminOverview }
  | { tab: "due"; data: AdminDueRow[] }
  | { tab: "closed"; data: AdminClosedRow[] }
  | { tab: "kyc"; data: AdminKycRow[] }
  | { tab: "verify"; data: AdminVerify };

export function AdminPage() {
  const [tab, setTab] = useState<AdminTabId>(() =>
    typeof window === "undefined" ? "overview" : defaultAdminTab(window.location.hash),
  );
  const [load, setLoad] = useState<Load | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const refresh = useCallback(async (active: AdminTabId) => {
    setLoading(true);
    try {
      if (active === "overview") {
        setLoad({ tab: "overview", data: await api.adminPartnerOverview() });
      } else if (active === "due") {
        setLoad({ tab: "due", data: (await api.adminPartnerDue()).rows });
      } else if (active === "closed") {
        setLoad({ tab: "closed", data: (await api.adminPartnerClosed()).rows });
      } else if (active === "kyc") {
        setLoad({ tab: "kyc", data: (await api.adminPartnerKyc()).rows });
      } else {
        setLoad({ tab: "verify", data: await api.adminPartnerVerify() });
      }
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "อ่านข้อมูลไม่ได้");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const onHash = () => setTab(defaultAdminTab(window.location.hash));
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  useEffect(() => {
    void refresh(tab);
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void refresh(tab);
    }, ADMIN_POLL_MS);
    const onVisible = () => {
      if (document.visibilityState === "visible") void refresh(tab);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [refresh, tab]);

  function choose(next: AdminTabId) {
    const url = `${window.location.pathname}${window.location.search}#${next}`;
    window.history.replaceState(null, "", url);
    setTab(next);
  }

  return (
    <div className="mx-auto flex max-w-5xl flex-col gap-4">
      <header>
        <h1 className="text-lg font-semibold text-[var(--color-foreground)]">พาร์ทเนอร์</h1>
        <p className="text-sm text-[var(--color-muted)]">อ่านอย่างเดียว · แก้สมุดทาง Telegram คำสั่ง p</p>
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

      {error ? (
        <p className="rounded-lg border border-[var(--color-danger)]/40 bg-[var(--color-danger)]/10 px-3 py-2 text-sm text-[var(--color-danger)]">
          {error}
        </p>
      ) : null}
      {loading && load?.tab !== tab ? <p className="text-sm text-[var(--color-muted)]">กำลังโหลด…</p> : null}
      {tab === "overview" && load?.tab === "overview" ? <Overview data={load.data} /> : null}
      {tab === "due" && load?.tab === "due" ? <Due rows={load.data} /> : null}
      {tab === "closed" && load?.tab === "closed" ? <Closed rows={load.data} /> : null}
      {tab === "kyc" && load?.tab === "kyc" ? <Kyc rows={load.data} /> : null}
      {tab === "verify" && load?.tab === "verify" ? <Verify data={load.data} /> : null}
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

function Overview({ data }: { data: AdminOverview }) {
  const failed = accountBanner(data);
  const warning = warningBanner(data);
  const showMoney = data.show_valuation && data.account_ok;
  return (
    <div className="flex flex-col gap-3">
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

function Due({ rows }: { rows: AdminDueRow[] }) {
  if (rows.length === 0) return <p className="text-sm text-[var(--color-muted)]">ไม่มีรายการค้าง</p>;
  return (
    <div className="flex flex-col gap-2">
      {rows.map((row, index) => (
        <article
          key={`${row.section}-${row.name}-${index}`}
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
