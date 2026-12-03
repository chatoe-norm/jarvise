import { useCallback, useEffect, useMemo, useState } from "react";
import { Users } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useConfirm } from "@/components/ui/confirm-dialog";
import {
  api,
  PartnerApprovalConflictError,
  type PartnerOwnerOverview,
  type PartnerWebAccount,
} from "@/lib/api";
import { formatUnitsE8 } from "@/lib/partnerUnits";
import { formatDecisionStamp } from "@/lib/utils";

function approvalBadge(status: string): { label: string; variant: "ok" | "danger" | "outline" | "muted" } {
  if (status === "approved") return { label: "อนุมัติแล้ว", variant: "ok" };
  if (status === "rejected") return { label: "ปฏิเสธ", variant: "danger" };
  if (status === "pending") return { label: "รออนุมัติ", variant: "outline" };
  return { label: status || "—", variant: "muted" };
}

function kindTh(kind: string): string {
  if (kind === "deposit") return "ฝาก";
  if (kind === "convert") return "ทบกำไร";
  if (kind === "withdraw_profit") return "ถอนกำไร";
  if (kind === "close") return "ปิดพอร์ต";
  return kind;
}

export function PartnerPage() {
  const [data, setData] = useState<PartnerOwnerOverview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  // True when the last refresh failed: whatever is on screen may be out of date.
  const [loadFailed, setLoadFailed] = useState(false);
  const [query, setQuery] = useState("");
  const [busyId, setBusyId] = useState<string | null>(null);
  const { confirm, dialog } = useConfirm();

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const next = await api.partnerOwnerOverview();
      setData(next);
      setError(null);
      setLoadFailed(false);
    } catch (err) {
      setLoadFailed(true);
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const accounts = useMemo(() => {
    const rows = data?.web_accounts ?? [];
    const q = query.trim().toLowerCase();
    if (!q) return rows;
    return rows.filter((row) => {
      const hay = [
        row.display_name,
        row.email ?? "",
        row.partner_id,
        row.ledger_name ?? "",
        row.approval_status,
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }, [data?.web_accounts, query]);

  const pending = useMemo(
    () => (data?.web_accounts ?? []).filter((r) => r.approval_status === "pending"),
    [data?.web_accounts],
  );

  async function setApproval(row: PartnerWebAccount, status: "approved" | "rejected") {
    const label = row.display_name || row.partner_id;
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
    try {
      await api.partnerSetWebApproval(row.partner_id, status, row.approval_status);
      await load();
    } catch (err) {
      if (err instanceof PartnerApprovalConflictError) {
        await load();
        const current = err.approvalStatus
          ? `สถานะปัจจุบัน: ${approvalBadge(err.approvalStatus).label}`
          : err.message;
        setError(current);
      } else {
        setError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      setBusyId(null);
    }
  }

  function actionButtons(row: PartnerWebAccount) {
    // Never act on rows that may be stale after a failed refresh.
    const busy = busyId === row.partner_id || loadFailed;
    if (row.approval_status === "pending") {
      return (
        <div className="flex flex-wrap gap-2">
          <Button size="sm" disabled={busy} onClick={() => void setApproval(row, "approved")}>
            อนุมัติ
          </Button>
          <Button
            size="sm"
            variant="outline"
            disabled={busy}
            onClick={() => void setApproval(row, "rejected")}
          >
            ปฏิเสธ
          </Button>
        </div>
      );
    }
    if (row.approval_status === "rejected") {
      return (
        <Button size="sm" disabled={busy} onClick={() => void setApproval(row, "approved")}>
          อนุมัติ
        </Button>
      );
    }
    if (row.approval_status === "approved") {
      return (
        <Button
          size="sm"
          variant="outline"
          disabled={busy}
          onClick={() => void setApproval(row, "rejected")}
        >
          ปฏิเสธ
        </Button>
      );
    }
    return <span className="text-xs text-[var(--color-muted)]">—</span>;
  }

  const emptyAccountsLabel = query.trim() ? "ไม่พบที่ตรงกับคำค้น" : "ยังไม่มีบัญชีเว็บ";

  return (
    <div className="space-y-4">
      {dialog}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-lg font-semibold tracking-tight">Partner</h1>
          <p className="text-sm text-[var(--color-muted)]">
            จัดการสมัครเว็บและดูสรุปพอร์ตร่วม — ยืนยันเงินยังอยู่ที่ Telegram
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={() => void load()} disabled={loading}>
          {loading ? "กำลังโหลด…" : "รีเฟรช"}
        </Button>
      </div>

      {error ? (
        <Card>
          <CardContent className="space-y-1 pt-4 text-sm text-[var(--color-danger)]">
            <p>{error}</p>
            {loadFailed && data ? (
              <p className="text-xs">
                โหลดข้อมูลล่าสุดไม่สำเร็จ — ข้อมูลที่แสดงอาจไม่เป็นปัจจุบัน และปุ่มอนุมัติ/ปฏิเสธถูกปิดไว้จนกว่าจะรีเฟรชสำเร็จ
              </p>
            ) : null}
          </CardContent>
        </Card>
      ) : null}

      {loadFailed && !data ? (
        <Card>
          <CardContent className="pt-4 text-sm text-[var(--color-muted)]">
            ยังโหลดข้อมูล Partner ไม่ได้ จึงไม่แสดงตัวเลข — กดรีเฟรชเมื่อแก้ปัญหาแล้ว
          </CardContent>
        </Card>
      ) : null}

      {data?.note_th ? (
        <Card>
          <CardContent className="pt-4 text-sm text-[var(--color-muted)]">{data.note_th}</CardContent>
        </Card>
      ) : null}

      {loadFailed && !data ? null : (
        <>
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <Card>
              <CardContent className="pt-4">
                <p className="text-xs text-[var(--color-muted)]">รออนุมัติเว็บ</p>
                <p className="text-2xl font-semibold tabular-nums">{data ? pending.length : "—"}</p>
              </CardContent>
            </Card>
            <Card>
              <CardContent className="pt-4">
                <p className="text-xs text-[var(--color-muted)]">บัญชีเว็บทั้งหมด</p>
                <p className="text-2xl font-semibold tabular-nums">{data?.web_accounts.length ?? "—"}</p>
              </CardContent>
            </Card>
            <Card>
              <CardContent className="pt-4">
                <p className="text-xs text-[var(--color-muted)]">พาร์ทเนอร์ถือหน่วย</p>
                <p className="text-2xl font-semibold tabular-nums">{data?.portfolio.active_count ?? "—"}</p>
              </CardContent>
            </Card>
            <Card>
              <CardContent className="pt-4">
                <p className="text-xs text-[var(--color-muted)]">รายการเงินค้าง</p>
                <p className="text-2xl font-semibold tabular-nums">{data?.pending_requests.length ?? "—"}</p>
              </CardContent>
            </Card>
          </div>

          <Card>
            <CardHeader className="flex flex-row items-center justify-between gap-3 space-y-0">
              <CardTitle className="flex items-center gap-2 text-base">
                <Users className="h-4 w-4" />
                คิวสมัคร / บัญชีเว็บ
              </CardTitle>
              <input
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="ค้นชื่อ / id"
                className="h-9 w-full max-w-[14rem] rounded-md border border-[var(--color-border)] bg-transparent px-3 text-sm"
              />
            </CardHeader>
            <CardContent className="overflow-x-auto">
              {loading && !data ? (
                <p className="text-sm text-[var(--color-muted)]">กำลังโหลด…</p>
              ) : accounts.length === 0 ? (
                <p className="text-sm text-[var(--color-muted)]">{emptyAccountsLabel}</p>
              ) : (
                <table className="w-full min-w-[40rem] text-left text-sm">
                  <thead className="text-xs text-[var(--color-muted)]">
                    <tr className="border-b border-[var(--color-border)]">
                      <th className="py-2 pr-3 font-medium">ชื่อ</th>
                      <th className="py-2 pr-3 font-medium">สถานะ</th>
                      <th className="py-2 pr-3 font-medium">สมัคร</th>
                      <th className="py-2 font-medium">การทำงาน</th>
                    </tr>
                  </thead>
                  <tbody>
                    {accounts.map((row) => {
                      const badge = approvalBadge(row.approval_status);
                      const stamp = formatDecisionStamp(row.created_at_ms);
                      return (
                        <tr key={row.partner_id} className="border-b border-[var(--color-border)]/60">
                          <td className="py-3 pr-3 align-top">
                            <div className="font-medium">{row.display_name || "—"}</div>
                            <div className="text-xs text-[var(--color-muted)]">{row.partner_id}</div>
                            {row.email ? (
                              <div className="text-xs text-[var(--color-muted)]">{row.email}</div>
                            ) : null}
                            {row.has_line || row.has_google ? (
                              <div className="text-xs text-[var(--color-muted)]">
                                เชื่อมแล้ว:{" "}
                                {[row.has_line ? "LINE" : "", row.has_google ? "Google" : ""]
                                  .filter(Boolean)
                                  .join(" · ")}
                              </div>
                            ) : null}
                          </td>
                          <td className="py-3 pr-3 align-top">
                            <Badge variant={badge.variant}>{badge.label}</Badge>
                          </td>
                          <td className="py-3 pr-3 align-top tabular-nums text-xs">
                            <div>{stamp.date}</div>
                            <div className="text-[var(--color-muted)]">{stamp.time}</div>
                          </td>
                          <td className="py-3 align-top">{actionButtons(row)}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )}
            </CardContent>
          </Card>

          <div className="grid gap-4 lg:grid-cols-2">
            <Card>
              <CardHeader>
                <CardTitle className="text-base">สรุปพอร์ตร่วม</CardTitle>
              </CardHeader>
              <CardContent className="space-y-3 text-sm">
                <p className="text-[var(--color-muted)]">
                  ถือหน่วย {data?.portfolio.active_count ?? 0} · ปิดแล้ว {data?.portfolio.closed_count ?? 0}
                  {data?.ledger ? (
                    <>
                      {" "}
                      · สมุด{data.ledger.ok ? "ตรงกัน" : `ไม่ตรง ${data.ledger.mismatch_count} รายการ`}
                    </>
                  ) : null}
                </p>
                {(data?.portfolio.active.length ?? 0) === 0 ? (
                  <p className="text-[var(--color-muted)]">ยังไม่มีพาร์ทเนอร์ถือหน่วย</p>
                ) : (
                  <ul className="space-y-2">
                    {data?.portfolio.active.map((p) => (
                      <li key={p.partner_id} className="rounded-md border border-[var(--color-border)] px-3 py-2">
                        <div className="font-medium">
                          {p.name}
                          {p.is_admin ? " · แอดมิน" : ""}
                          {p.telegram_bound ? " · TG" : ""}
                        </div>
                        <div className="text-xs text-[var(--color-muted)]">
                          ทุน {p.cost_usdt} USDT · {formatUnitsE8(p.units_e8)} หน่วย
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="text-base">รายการเงินค้าง</CardTitle>
              </CardHeader>
              <CardContent className="space-y-3 text-sm">
                {(data?.pending_requests.length ?? 0) === 0 ? (
                  <p className="text-[var(--color-muted)]">ไม่มีรายการค้าง</p>
                ) : (
                  <ul className="space-y-2">
                    {data?.pending_requests.map((req) => (
                      <li key={req.request_id} className="rounded-md border border-[var(--color-border)] px-3 py-2">
                        <div className="font-medium">
                          {req.partner_name} · {kindTh(req.kind)}
                        </div>
                        <div className="text-xs text-[var(--color-muted)]">
                          {req.request_id} · ยืนยันใน Telegram
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
              </CardContent>
            </Card>
          </div>

          <Card>
            <CardHeader>
              <CardTitle className="text-base">KYC / ข้อมูลรับเงิน</CardTitle>
            </CardHeader>
            <CardContent className="overflow-x-auto">
              {(data?.kyc.length ?? 0) === 0 ? (
                <p className="text-sm text-[var(--color-muted)]">ยังไม่มีข้อมูล</p>
              ) : (
                <table className="w-full min-w-[28rem] text-left text-sm">
                  <thead className="text-xs text-[var(--color-muted)]">
                    <tr className="border-b border-[var(--color-border)]">
                      <th className="py-2 pr-3 font-medium">ชื่อ</th>
                      <th className="py-2 pr-3 font-medium">สถานะพอร์ต</th>
                      <th className="py-2 font-medium">KYC</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data?.kyc.map((row) => (
                      <tr key={row.partner_id} className="border-b border-[var(--color-border)]/60">
                        <td className="py-2 pr-3">{row.name}</td>
                        <td className="py-2 pr-3">{row.status}</td>
                        <td className="py-2">
                          {row.state === "saved"
                            ? `${row.bank_code ?? "—"} · …${row.account_last4 ?? ""}`
                            : "ยังไม่มี"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </CardContent>
          </Card>
        </>
      )}
    </div>
  );
}
