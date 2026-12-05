import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  api,
  PartnerApprovalConflictError,
  type PartnerOwnerOverview,
  type PartnerWebAccount,
} from "@/lib/api";
import { ActionMenu } from "@/components/ui/action-menu";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { DataTable } from "@/components/ui/data-table";
import { dueMenuActions, partnerMenuEntries, webApprovalActions } from "@/lib/partnerMenus";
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
  feeShareLabel,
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
  type AdminPartnerSettings,
  type AdminTabId,
  type AdminVerify,
  type AdminWebCommand,
} from "@/lib/adminPartner";
import { cn, formatDecisionStamp } from "@/lib/utils";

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
  const [commandsReady, setCommandsReady] = useState(false);
  const [accounts, setAccounts] = useState<PartnerOwnerOverview | null>(null);
  const [accountsFailed, setAccountsFailed] = useState(false);
  const [portfolioStatus, setPortfolioStatus] = useState<Record<string, string>>({});
  const [shareTarget, setShareTarget] = useState<{ name: string; bps: number | undefined } | null>(null);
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
    if (active === "settings") {
      if (!stale()) {
        setLoading(false);
        setError(null);
      }
      return;
    }
    setLoading(true);
    try {
      switch (active) {
        case "accounts": {
          const data = await api.partnerOwnerOverview();
          if (stale()) return;
          setAccounts(data);
          setAccountsFailed(false);
          break;
        }
        case "commands": {
          const listed = await api.adminPartnerCommands();
          if (stale()) return;
          setCommands(listed.rows);
          setCommandsReady(true);
          break;
        }
        case "overview": {
          const data = await api.adminPartnerOverview();
          if (stale()) return;
          setLoad({ tab: "overview", data });
          break;
        }
        case "due": {
          const data = await api.adminPartnerDue();
          if (stale()) return;
          setLoad({ tab: "due", data: data.rows });
          break;
        }
        case "closed": {
          const data = await api.adminPartnerClosed();
          if (stale()) return;
          setLoad({ tab: "closed", data: data.rows });
          break;
        }
        case "kyc": {
          const [kycResult, ownerResult] = await Promise.allSettled([
            api.adminPartnerKyc(),
            api.partnerOwnerOverview(),
          ]);
          if (stale()) return;
          if (ownerResult.status === "fulfilled") {
            const status: Record<string, string> = {};
            for (const row of ownerResult.value.kyc) status[row.name] = row.status;
            setPortfolioStatus(status);
          } else {
            setPortfolioStatus({});
          }
          if (kycResult.status === "rejected") {
            throw kycResult.reason instanceof Error
              ? kycResult.reason
              : new Error("อ่านข้อมูลไม่ได้");
          }
          setLoad({ tab: "kyc", data: kycResult.value.rows });
          break;
        }
        case "verify": {
          const data = await api.adminPartnerVerify();
          if (stale()) return;
          setLoad({ tab: "verify", data });
          break;
        }
        default: {
          const _never: never = active;
          return _never;
        }
      }
      setError(null);
    } catch (err) {
      if (stale()) return;
      if (active === "accounts") setAccountsFailed(true);
      setError(err instanceof Error ? err.message : "อ่านข้อมูลไม่ได้");
    } finally {
      if (!stale()) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const onHash = () => {
      const next = defaultAdminTab(window.location.hash);
      if (next !== activeTab.current) setLoading(true);
      setTab(next);
    };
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
    if (next !== tab) setLoading(true);
    setTab(next);
  }

  async function postCommand(body: AdminCommandBody): Promise<boolean> {
    setBusy(true);
    try {
      const result = await api.adminPartnerCommand(buildCommand(body));
      if (!result.ok) {
        setNotice(result.message_th || "ทำไม่สำเร็จ");
        setExpiresAt(null);
        return false;
      }
      setNotice("ส่งไปยืนยันใน Telegram แล้ว");
      setExpiresAt(
        result.status === "awaiting_telegram_confirm" && result.expires_at_ms != null ? result.expires_at_ms : null,
      );
      void refresh(activeTab.current);
      return true;
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "ทำไม่สำเร็จ");
      setExpiresAt(null);
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function submit() {
    if (!draft || busy || !requiredReady(draft) || !reasonReady(draft)) return;
    const ok = await postCommand(toBody(draft));
    if (ok) setDraft(null);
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

  const tabReady =
    tab === "settings" ||
    (tab === "accounts" && accounts != null) ||
    (tab === "commands" && commandsReady) ||
    load?.tab === tab;
  const showLoading = loading && !tabReady;

  return (
    <div className="mx-auto flex max-w-7xl flex-col gap-4">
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
      {error && tab !== "accounts" ? (
        <p className="rounded-lg border border-[var(--color-danger)]/40 bg-[var(--color-danger)]/10 px-3 py-2 text-sm text-[var(--color-danger)]">
          {error}
        </p>
      ) : null}
      {showLoading ? <p className="text-sm text-[var(--color-muted)]">กำลังโหลด…</p> : null}
      {tab === "overview" && load?.tab === "overview" ? (
        <Overview data={load.data} onDraft={setDraft} onShare={setShareTarget} />
      ) : null}
      {tab === "accounts" && !showLoading ? (
        <Accounts
          data={accounts}
          failed={accountsFailed}
          error={error}
          loading={loading}
          onRefresh={() => refresh("accounts")}
        />
      ) : null}
      {tab === "due" && load?.tab === "due" ? (
        <Due rows={load.data} busy={busy} onDraft={setDraft} onResend={(id) => void resend(id)} />
      ) : null}
      {tab === "closed" && load?.tab === "closed" ? <Closed rows={load.data} /> : null}
      {tab === "kyc" && load?.tab === "kyc" ? (
        <Kyc rows={load.data} statusByName={portfolioStatus} />
      ) : null}
      {tab === "verify" && load?.tab === "verify" ? <Verify data={load.data} /> : null}
      {tab === "commands" && commandsReady ? <CommandList rows={commands} /> : null}
      {tab === "settings" ? (
        <ShareSettings
          busy={busy}
          onCommand={(body) => {
            void postCommand(body);
          }}
        />
      ) : null}
      {draft ? (
        <CommandDialog
          draft={draft}
          busy={busy}
          onChange={setDraft}
          onClose={() => setDraft(null)}
          onSubmit={() => void submit()}
        />
      ) : null}
      {shareTarget ? (
        <ShareDialog
          name={shareTarget.name}
          bps={shareTarget.bps}
          busy={busy}
          onClose={() => setShareTarget(null)}
          onCommand={(body) => {
            void postCommand(body);
          }}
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

const fieldClass = "mt-1 w-full rounded-md border border-[var(--color-border)] bg-transparent px-3 py-2";

function ShareSettings({
  busy,
  onCommand,
}: {
  busy: boolean;
  onCommand: (body: AdminCommandBody) => void;
}) {
  const [settings, setSettings] = useState<AdminPartnerSettings | null>(null);
  const [defaultPct, setDefaultPct] = useState("");
  const [convert, setConvert] = useState("");
  const [withdraw, setWithdraw] = useState("");
  const [deposit, setDeposit] = useState("");
  const [closeDays, setCloseDays] = useState("");
  const [requestHours, setRequestHours] = useState("");
  const [inviteHours, setInviteHours] = useState("");
  const [maxThb, setMaxThb] = useState("");
  const [spreadBps, setSpreadBps] = useState("");

  useEffect(() => {
    let live = true;
    void api.adminPartnerSettings().then((body) => {
      if (!live) return;
      setSettings(body);
      const next = body.settings;
      setDefaultPct(String(next.fee_default_bps / 100));
      setConvert(next.min_convert_share_usdt);
      setWithdraw(next.min_withdraw_cash_usdt);
      setDeposit(next.min_deposit_usdt);
      setCloseDays(String(next.close_min_days));
      setRequestHours(String(next.request_ttl_hours));
      setInviteHours(String(next.invite_ttl_hours));
      setMaxThb(next.max_deposit_thb);
      setSpreadBps(String(next.fx_spread_bps));
    });
    return () => {
      live = false;
    };
  }, []);

  return (
    <section className="rounded-xl border border-[var(--color-border)] bg-[var(--color-card)] p-3">
      <h2 className="text-sm font-semibold">ตั้งค่าพอร์ตร่วม</h2>
      <p className="mt-1 text-xs text-[var(--color-muted)]">การเปลี่ยนค่าส่งไปยืนยันใน Telegram ก่อนบันทึก</p>
      <div className="mt-3 grid gap-3 sm:grid-cols-2">
        <label className="text-xs">
          ส่วนแบ่งค่าเริ่มต้น (%)
          <input className={fieldClass} value={defaultPct} onChange={(event) => setDefaultPct(event.target.value)} />
        </label>
        <label className="text-xs">
          ทบกำไรขั้นต่ำ (ส่วนแบ่ง USDT)
          <input className={fieldClass} value={convert} onChange={(event) => setConvert(event.target.value)} />
        </label>
        <label className="text-xs">
          ถอนกำไรขั้นต่ำ (USDT)
          <input className={fieldClass} value={withdraw} onChange={(event) => setWithdraw(event.target.value)} />
        </label>
        <label className="text-xs">
          ฝากขั้นต่ำ (USDT)
          <input className={fieldClass} value={deposit} onChange={(event) => setDeposit(event.target.value)} />
        </label>
        <label className="text-xs">
          ปิดพอร์ตได้หลัง (วัน)
          <input className={fieldClass} value={closeDays} onChange={(event) => setCloseDays(event.target.value)} />
        </label>
        <label className="text-xs">
          คำขอหมดอายุ (ชม.)
          <input
            className={fieldClass}
            value={requestHours}
            onChange={(event) => setRequestHours(event.target.value)}
          />
        </label>
        <label className="text-xs">
          ลิงก์เชิญหมดอายุ (ชม.)
          <input
            className={fieldClass}
            value={inviteHours}
            onChange={(event) => setInviteHours(event.target.value)}
          />
        </label>
        <label className="text-xs">
          ฝากสูงสุด (THB)
          <input className={fieldClass} value={maxThb} onChange={(event) => setMaxThb(event.target.value)} />
        </label>
        <label className="text-xs">
          สเปรดเรทฝาก (bps)
          <input className={fieldClass} value={spreadBps} onChange={(event) => setSpreadBps(event.target.value)} />
        </label>
      </div>
      <div className="mt-3 flex flex-wrap gap-2">
        <Button
          type="button"
          size="sm"
          disabled={busy || defaultPct.trim() === ""}
          onClick={() => onCommand({ cmd: "fee", mode: "default", percent: defaultPct.trim() })}
        >
          ส่งส่วนแบ่งค่าเริ่มต้น
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy || convert.trim() === ""}
          onClick={() => onCommand({ cmd: "limits", kind: "convert", value: convert.trim() })}
        >
          ส่งขั้นต่ำทบกำไร
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy || withdraw.trim() === ""}
          onClick={() => onCommand({ cmd: "limits", kind: "withdraw", value: withdraw.trim() })}
        >
          ส่งขั้นต่ำถอน
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy || deposit.trim() === ""}
          onClick={() => onCommand({ cmd: "limits", kind: "deposit", value: deposit.trim() })}
        >
          ส่งขั้นต่ำฝาก
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy || closeDays.trim() === ""}
          onClick={() => onCommand({ cmd: "limits", kind: "close", value: closeDays.trim() })}
        >
          ส่งจำนวนวันปิดพอร์ต
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy || requestHours.trim() === ""}
          onClick={() => onCommand({ cmd: "limits", kind: "request", value: requestHours.trim() })}
        >
          ส่งอายุคำขอ
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy || inviteHours.trim() === ""}
          onClick={() => onCommand({ cmd: "limits", kind: "invite", value: inviteHours.trim() })}
        >
          ส่งอายุลิงก์เชิญ
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy || maxThb.trim() === ""}
          onClick={() => onCommand({ cmd: "limits", kind: "maxthb", value: maxThb.trim() })}
        >
          ส่งฝากสูงสุด
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy || spreadBps.trim() === ""}
          onClick={() => onCommand({ cmd: "limits", kind: "spread", value: spreadBps.trim() })}
        >
          ส่งสเปรดเรท
        </Button>
      </div>
      {settings && settings.log.length > 0 ? (
        <ul className="mt-3 flex flex-col gap-1 text-xs text-[var(--color-muted)]">
          {settings.log.slice(0, 5).map((row) => (
            <li key={row.id}>
              {row.partner_name ? `${row.partner_name} · ` : ""}
              {row.key} {row.old_value ?? "—"} → {row.new_value ?? "—"}
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}

function PartnerShare({
  name,
  bps,
  busy,
  onCommand,
}: {
  name: string;
  bps: number | undefined;
  busy: boolean;
  onCommand: (body: AdminCommandBody) => void;
}) {
  const [custom, setCustom] = useState(false);
  const [pct, setPct] = useState(bps == null ? "" : String(bps / 100));
  return (
    <form
      className="mt-2 flex flex-wrap items-end gap-2"
      onSubmit={(event) => {
        event.preventDefault();
        onCommand({ cmd: "fee", mode: "partner", name, percent: custom ? pct.trim() : "default" });
      }}
    >
      <span className="text-xs font-medium">ส่วนแบ่ง</span>
      <label className="flex items-center gap-1 text-xs">
        <input type="radio" name={`${name}-share`} checked={!custom} onChange={() => setCustom(false)} />
        ใช้ค่าเริ่มต้น
      </label>
      <label className="flex items-center gap-1 text-xs">
        <input type="radio" name={`${name}-share`} checked={custom} onChange={() => setCustom(true)} />
        กำหนดเอง %
      </label>
      {custom ? (
        <input className="w-24 rounded-md border border-[var(--color-border)] bg-transparent px-2 py-1 text-sm" value={pct} onChange={(event) => setPct(event.target.value)} />
      ) : null}
      <Button type="submit" size="sm" variant="outline" disabled={busy || (custom && pct.trim() === "")}>
        ส่งส่วนแบ่ง
      </Button>
    </form>
  );
}

function approvalBadge(status: string): { label: string; variant: "ok" | "danger" | "outline" | "muted" } {
  if (status === "approved") return { label: "อนุมัติแล้ว", variant: "ok" };
  if (status === "rejected") return { label: "ปฏิเสธ", variant: "danger" };
  if (status === "pending") return { label: "รออนุมัติ", variant: "outline" };
  return { label: status || "—", variant: "muted" };
}

const USERNAME_ADMIN_TH: Record<string, string> = {
  invalid_length: "ความยาวชื่อไม่ถูกต้อง",
  invalid_chars: "ต้องมีตัวอักษร ตัวเลข หรือพยัญชนะไทยอย่างน้อย 1 ตัว ใช้ได้ A–Z, 0–9, _ . - และภาษาไทย",
  reserved: "ชื่อนี้สงวนไว้",
  taken: "ชื่อนี้ถูกใช้แล้ว",
  unchanged: "ชื่อนี้เป็นชื่อปัจจุบันอยู่แล้ว เปลี่ยนเฉพาะตัวพิมพ์ไม่นับเป็นชื่อใหม่",
  limit_reached: "ตั้งชื่อได้ครบจำนวนแล้ว",
  cooldown: "ยังไม่ถึงเวลาเปลี่ยนชื่อ",
  not_allowed: "ยังตั้งชื่อไม่ได้",
  not_found: "ไม่พบบัญชีนี้",
};

function Accounts({
  data,
  failed,
  error,
  loading,
  onRefresh,
}: {
  data: PartnerOwnerOverview | null;
  failed: boolean;
  error: string | null;
  loading: boolean;
  onRefresh: () => Promise<void>;
}) {
  const [query, setQuery] = useState("");
  const [busyId, setBusyId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [nameDraft, setNameDraft] = useState<Record<string, string>>({});
  const { confirm, dialog } = useConfirm();
  const accounts = useMemo(() => {
    const rows = data?.web_accounts ?? [];
    const q = query.trim().toLowerCase();
    if (!q) return rows;
    return rows.filter((row) => {
      const hay = [row.display_name, row.email ?? "", row.partner_id, row.ledger_name ?? "", row.approval_status]
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }, [data?.web_accounts, query]);
  const pending = useMemo(
    () => (data?.web_accounts ?? []).filter((row) => row.approval_status === "pending"),
    [data?.web_accounts],
  );

  async function setUsername(row: PartnerWebAccount) {
    const username = (nameDraft[row.partner_id] || "").trim();
    if (!username) {
      setActionError("ใส่ชื่อผู้ใช้");
      return;
    }
    setBusyId(row.partner_id);
    setActionError(null);
    try {
      await api.partnerSetWebUsername(row.partner_id, username);
      setNameDraft((prev) => ({ ...prev, [row.partner_id]: "" }));
      await onRefresh();
    } catch (err) {
      const code = err instanceof Error ? err.message : "";
      setActionError(USERNAME_ADMIN_TH[code] || code || "ตั้งชื่อไม่สำเร็จ");
    } finally {
      setBusyId(null);
    }
  }

  async function setApproval(row: PartnerWebAccount, status: "approved" | "rejected") {
    const label = row.ledger_name || row.display_name || row.partner_id;
    const ok = await confirm(
      status === "approved"
        ? {
            title: `อนุมัติ ${label}?`,
            body: "บัญชีเว็บจะฝาก/ถอน/KYC ได้หลังอนุมัติ — ใช้ฟังก์ชันเดียวกับปุ่ม Telegram",
            confirmLabel: "อนุมัติ",
          }
        : {
            title: `ปฏิเสธ ${label}?`,
            body: "บัญชีจะเข้าไม่ได้สำหรับเงินและ KYC จนกว่าจะอนุมัติใหม่",
            confirmLabel: "ปฏิเสธ",
            tone: "danger",
          },
    );
    if (!ok) return;
    setBusyId(row.partner_id);
    setActionError(null);
    try {
      await api.partnerSetWebApproval(row.partner_id, status, row.approval_status);
      await onRefresh();
    } catch (err) {
      if (err instanceof PartnerApprovalConflictError) {
        await onRefresh();
        const current = err.approvalStatus
          ? `สถานะปัจจุบัน: ${approvalBadge(err.approvalStatus).label}`
          : err.message;
        setActionError(current);
      } else {
        setActionError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      setBusyId(null);
    }
  }

  const emptyAccountsLabel = query.trim() ? "ไม่พบที่ตรงกับคำค้น" : "ยังไม่มีบัญชีเว็บ";

  if (!data && !failed) {
    return <p className="text-sm text-[var(--color-muted)]">กำลังโหลด…</p>;
  }

  return (
    <div className="flex flex-col gap-3">
      {dialog}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm text-[var(--color-muted)]">อนุมัติบัญชีเว็บ — ยืนยันเงินยังอยู่ที่ Telegram</p>
        <Button type="button" variant="outline" size="sm" onClick={onRefresh} disabled={loading}>
          {loading ? "กำลังโหลด…" : "รีเฟรช"}
        </Button>
      </div>
      {error || actionError ? (
        <div className="space-y-1 rounded-lg border border-[var(--color-danger)]/40 bg-[var(--color-danger)]/10 px-3 py-2 text-sm text-[var(--color-danger)]">
          {error ? <p>{error}</p> : null}
          {actionError ? <p>{actionError}</p> : null}
          {failed && data ? (
            <p className="text-xs">
              โหลดข้อมูลล่าสุดไม่สำเร็จ — ข้อมูลที่แสดงอาจไม่เป็นปัจจุบัน และปุ่มอนุมัติ/ปฏิเสธถูกปิดไว้จนกว่าจะรีเฟรชสำเร็จ
            </p>
          ) : null}
        </div>
      ) : null}
      {failed && !data ? (
        <p className="text-sm text-[var(--color-muted)]">
          ยังโหลดข้อมูล Partner ไม่ได้ จึงไม่แสดงตัวเลข — กดรีเฟรชเมื่อแก้ปัญหาแล้ว
        </p>
      ) : null}
      {data?.note_th ? <p className="text-sm text-[var(--color-muted)]">{data.note_th}</p> : null}
      {failed && !data ? null : (
        <>
          <div className="grid gap-3 sm:grid-cols-2">
            <Stat label="รออนุมัติเว็บ" value={data ? String(pending.length) : "—"} />
            <Stat label="บัญชีเว็บทั้งหมด" value={data ? String(data.web_accounts.length) : "—"} />
          </div>
          <div className="flex justify-end">
            <input
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="ค้นชื่อ / id"
              className="h-9 w-full max-w-[14rem] rounded-md border border-[var(--color-border)] bg-transparent px-3 text-sm"
            />
          </div>
          <DataTable
            columns={[
              {
                id: "name",
                header: "ชื่อ",
                cell: (row) => (
                  <div>
                    <div className="font-medium">{row.ledger_name || row.display_name || "—"}</div>
                    <div className="text-xs text-[var(--color-muted)]">
                      ตั้งชื่อเอง {row.username_change_count ?? 0} ครั้ง
                    </div>
                    <div className="text-xs text-[var(--color-muted)]">{row.partner_id}</div>
                    {row.email ? <div className="text-xs text-[var(--color-muted)]">{row.email}</div> : null}
                    {row.has_line || row.has_google ? (
                      <div className="text-xs text-[var(--color-muted)]">
                        เชื่อมแล้ว:{" "}
                        {[row.has_line ? "LINE" : "", row.has_google ? "Google" : ""].filter(Boolean).join(" · ")}
                      </div>
                    ) : null}
                    <form
                      className="mt-2 flex flex-col gap-1"
                      onSubmit={(event) => {
                        event.preventDefault();
                        void setUsername(row);
                      }}
                    >
                      <input
                        value={nameDraft[row.partner_id] ?? ""}
                        onChange={(event) =>
                          setNameDraft((prev) => ({ ...prev, [row.partner_id]: event.target.value }))
                        }
                        placeholder="ชื่อผู้ใช้ใหม่"
                        aria-label={`ตั้งชื่อให้ ${row.ledger_name || row.display_name || row.partner_id}`}
                        autoComplete="off"
                        disabled={busyId !== null || failed}
                        className="h-9 w-full max-w-[14rem] rounded-md border border-[var(--color-border)] bg-transparent px-3 text-sm"
                      />
                      <Button type="submit" size="sm" variant="outline" disabled={busyId !== null || failed}>
                        ตั้งชื่อ
                      </Button>
                    </form>
                  </div>
                ),
              },
              {
                id: "status",
                header: "สถานะ",
                cell: (row) => {
                  const badge = approvalBadge(row.approval_status);
                  return <Badge variant={badge.variant}>{badge.label}</Badge>;
                },
              },
              {
                id: "created",
                header: "สมัคร",
                numeric: true,
                cell: (row) => {
                  const stamp = formatDecisionStamp(row.created_at_ms);
                  return (
                    <div className="text-xs">
                      <div>{stamp.date}</div>
                      <div className="text-[var(--color-muted)]">{stamp.time}</div>
                    </div>
                  );
                },
              },
              {
                id: "actions",
                header: "การทำงาน",
                cell: (row) => {
                  const locked = busyId === row.partner_id || failed;
                  const actions = webApprovalActions(row.approval_status, locked);
                  if (actions.length === 0) return <span className="text-xs text-[var(--color-muted)]">—</span>;
                  return (
                    <ActionMenu
                      items={actions.map((action) => ({
                        label: action.label,
                        disabled: action.disabled,
                        onSelect: () => void setApproval(row, action.status),
                      }))}
                    />
                  );
                },
              },
            ]}
            rows={accounts}
            rowKey={(row) => row.partner_id}
            emptyText={emptyAccountsLabel}
            pageResetKey={query}
          />
        </>
      )}
    </div>
  );
}

function ShareDialog({
  name,
  bps,
  busy,
  onCommand,
  onClose,
}: {
  name: string;
  bps: number | undefined;
  busy: boolean;
  onCommand: (body: AdminCommandBody) => void;
  onClose: () => void;
}) {
  return (
    <div
      className="fixed inset-0 z-[70] flex items-end bg-black/70 backdrop-blur-sm sm:items-center sm:justify-center sm:p-4"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="partner-share-title"
        className="max-h-[90vh] w-full overflow-y-auto rounded-t-2xl border border-[var(--color-border)] bg-[var(--color-card)] p-5 shadow-2xl sm:max-w-md sm:rounded-xl"
        onClick={(event) => event.stopPropagation()}
      >
        <h2 id="partner-share-title" className="text-base font-semibold">
          ตั้งส่วนแบ่ง
        </h2>
        <p className="mt-1 text-xs text-[var(--color-muted)]">{name} · ส่งไปให้กดยืนยันใน Telegram</p>
        <PartnerShare name={name} bps={bps} busy={busy} onCommand={onCommand} />
        <div className="mt-4 flex justify-end">
          <Button type="button" variant="outline" onClick={onClose}>
            ปิด
          </Button>
        </div>
      </div>
    </div>
  );
}

function Overview({
  data,
  onDraft,
  onShare,
}: {
  data: AdminOverview;
  onDraft: (draft: Draft) => void;
  onShare: (target: { name: string; bps: number | undefined }) => void;
}) {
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
      <DataTable
        columns={[
          {
            id: "name",
            header: "ชื่อ",
            cell: (row) => (
              <div className="font-medium">
                {row.name}
                {row.bound ? <span className="ml-2 text-xs font-normal text-[var(--color-muted)]">TG</span> : null}
                {row.fee_source === "admin" ? (
                  <span className="ml-2 text-xs font-normal text-[var(--color-muted)]">แอดมิน</span>
                ) : null}
              </div>
            ),
          },
          {
            id: "joined",
            header: "เข้าร่วม",
            numeric: true,
            cell: (row) => fmtBangkok(row.joined_ms),
          },
          {
            id: "units",
            header: "หน่วย",
            numeric: true,
            cell: (row) => (
              <div>
                <div>{fmtUnits(row.units)}</div>
                <div className="text-xs text-[var(--color-muted)]">สัดส่วน {row.share}</div>
              </div>
            ),
          },
          { id: "cost", header: "ทุน", numeric: true, cell: (row) => fmtUsdt(row.cost) },
          {
            id: "value",
            header: "มูลค่า",
            numeric: true,
            cell: (row) => `${stateMark(showMoney ? row.state : null)} ${partnerMoney(row.value, showMoney)}`,
          },
          {
            id: "profit",
            header: "กำไร",
            numeric: true,
            cell: (row) => partnerMoney(row.profit, showMoney),
          },
          {
            id: "fee",
            header: "ค่าธรรมเนียมถ้าปิด",
            numeric: true,
            cell: (row) => partnerMoney(row.fee_if_closed, showMoney),
          },
          {
            id: "share",
            header: "ส่วนแบ่ง",
            cell: (row) => feeShareLabel(row.fee_bps, row.fee_source),
          },
          {
            id: "actions",
            header: "",
            cell: (row) => (
              <ActionMenu
                items={partnerMenuEntries(row.name, row.fee_source).map((entry) => ({
                  label: entry.label,
                  onSelect: () => {
                    if (entry.draft.kind === "share") onShare({ name: row.name, bps: row.fee_bps });
                    else onDraft(entry.draft);
                  },
                }))}
              />
            ),
          },
        ]}
        rows={data.partners}
        rowKey={(row) => row.id}
        emptyText="ยังไม่มีพาร์ทเนอร์"
        pageResetKey="overview"
      />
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
  const items = rows.map((row, index) => ({
    ...row,
    key: `${row.section}-${row.name}-${row.request_id ?? index}`,
  }));
  return (
    <DataTable
      columns={[
        { id: "section", header: "กลุ่ม", cell: (row) => sectionLabel(row.section) },
        { id: "name", header: "ชื่อ", cell: (row) => row.name },
        { id: "kind", header: "ประเภท", cell: (row) => row.kind_label },
        {
          id: "amount",
          header: "จำนวน",
          numeric: true,
          cell: (row) => (row.amount == null ? "—" : `${fmtUsdt(row.amount)} USDT`),
        },
        { id: "age", header: "อายุ", numeric: true, cell: (row) => fmtAge(row.age_ms) },
        {
          id: "expires",
          header: "หมดอายุ",
          numeric: true,
          cell: (row) => (row.expires_at_ms == null ? "—" : fmtBangkok(row.expires_at_ms)),
        },
        { id: "request", header: "รหัสคำขอ", cell: (row) => row.request_id ?? "—" },
        {
          id: "actions",
          header: "",
          cell: (row) => {
            const actions = dueMenuActions(row.section, row.request_id);
            if (actions.length === 0) return <span className="text-xs text-[var(--color-muted)]">—</span>;
            return (
              <ActionMenu
                items={actions.map((action) => ({
                  label: action.label,
                  disabled: action.kind === "resend" && busy,
                  onSelect: () => {
                    if (action.kind === "resend") onResend(row.request_id ?? "");
                    else if (action.kind === "paid") onDraft(blankPaid(row.name));
                    else if (action.kind === "fix") onDraft(blankFix(row.name));
                    else {
                      onDraft({ kind: "carry", name: row.name, amount: row.amount ?? "", rate: "", reason: "" });
                    }
                  },
                }))}
              />
            );
          },
        },
      ]}
      rows={items}
      rowKey={(row) => row.key}
      emptyText="ไม่มีรายการค้าง"
      pageResetKey="due"
    />
  );
}

function Closed({ rows }: { rows: AdminClosedRow[] }) {
  return (
    <DataTable
      columns={[
        { id: "name", header: "ชื่อ", cell: (row) => row.name },
        { id: "closed", header: "ปิดเมื่อ", numeric: true, cell: (row) => fmtBangkok(row.closed_at_ms) },
        { id: "cash", header: "เงินสด", numeric: true, cell: (row) => `${fmtUsdt(row.cash)} USDT` },
        { id: "status", header: "สถานะ", cell: (row) => row.status },
      ]}
      rows={rows}
      rowKey={(row) => row.id}
      emptyText="ยังไม่มีพาร์ทเนอร์ที่ปิด"
      pageResetKey="closed"
    />
  );
}

function Kyc({ rows, statusByName }: { rows: AdminKycRow[]; statusByName: Record<string, string> }) {
  return (
    <DataTable
      columns={[
        { id: "label", header: "รายการ", cell: (row) => row.label },
        { id: "real", header: "ชื่อจริง", cell: (row) => row.real_name_mask ?? "—" },
        { id: "holder", header: "ชื่อบัญชี", cell: (row) => row.holder_name_mask ?? "—" },
        { id: "status", header: "สถานะพอร์ต", cell: (row) => statusByName[row.name] ?? "—" },
      ]}
      rows={rows}
      rowKey={(row) => row.name}
      emptyText="ยังไม่มีพาร์ทเนอร์"
      pageResetKey="kyc"
    />
  );
}

function Verify({ data }: { data: AdminVerify }) {
  if (data.ok) return <p className="text-sm">ตรงกัน</p>;
  const rows = data.codes.map((code, index) => ({ code, key: `${code}-${index}` }));
  return (
    <div className="flex flex-col gap-2">
      <p className="text-sm">ไม่ตรง {data.codes.length} รายการ</p>
      <DataTable
        columns={[{ id: "code", header: "รายการ", cell: (row) => verifyLabel(row.code) }]}
        rows={rows}
        rowKey={(row) => row.key}
        emptyText="ตรงกัน"
        pageResetKey="verify"
      />
    </div>
  );
}

function CommandList({ rows }: { rows: AdminWebCommand[] }) {
  return (
    <DataTable
      columns={[
        { id: "cmd", header: "คำสั่ง", cell: (row) => row.cmd },
        { id: "name", header: "ชื่อ", cell: (row) => row.partner_name ?? "—" },
        { id: "status", header: "สถานะ", cell: (row) => commandStatusLabel(row.status) },
        { id: "time", header: "เวลา", numeric: true, cell: (row) => fmtBangkok(row.created_ms) },
        { id: "reason", header: "เหตุผล", cell: (row) => row.reason ?? "—" },
      ]}
      rows={rows}
      rowKey={(row) => String(row.id)}
      emptyText="ยังไม่มีคำสั่งจากเว็บ"
      pageResetKey="commands"
    />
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
