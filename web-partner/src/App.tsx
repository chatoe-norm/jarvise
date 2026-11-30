import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Link, Navigate, Route, Routes, useNavigate } from "react-router-dom";
import {
  deposit,
  fetchCard,
  fetchMeta,
  fetchPositions,
  kycConfirm,
  kycDraft,
  login,
  logout,
  passkeyRegisterFinish,
  passkeyRegisterOptions,
  previewAction,
  signup,
  submitAction,
  totpEnable,
  totpSetup,
  type CardPayload,
  type Meta,
} from "./api";
import { BANK_OPTIONS, buildKycFormText } from "./banks";
import { PRIVACY_BODY, TERMS_BODY } from "./legal";
import {
  PROMPTPAY_PHONE_DISPLAY,
  promptpayQrSvg,
} from "./promptpay";

const USDT_SHORTCUTS = [100, 200, 300, 500] as const;
const KYC_WARNING =
  "กรอกข้อมูลจริงเท่านั้น ห้ามใช้บัญชีของคนอื่นหรือบัญชีปลอม บัญชีรับเงินต้องเป็นชื่อของคุณเอง เมื่อกดยืนยันบันทึกแล้วจะแก้ไขเองไม่ได้ ต้องติดต่อแอดมิน";

/** Portfolio UI only — login/signup stay available on every viewport. */
const APP_MAX_WIDTH_PX = 1024;

declare global {
  interface Window {
    google?: {
      accounts: {
        id: {
          initialize: (cfg: {
            client_id: string;
            callback: (resp: { credential: string }) => void;
          }) => void;
          renderButton: (
            el: HTMLElement,
            opts: { theme?: string; size?: string; width?: number; text?: string },
          ) => void;
        };
      };
    };
    liff?: {
      init: (cfg: { liffId: string }) => Promise<void>;
      isInClient: () => boolean;
      isLoggedIn: () => boolean;
      login: () => void;
      getIDToken: () => string | null;
    };
  }
}

function b64url(buf: ArrayBuffer): string {
  const bytes = new Uint8Array(buf);
  let s = "";
  for (let i = 0; i < bytes.length; i += 1) s += String.fromCharCode(bytes[i]!);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function fromB64url(value: string): ArrayBuffer {
  const raw = value.replace(/-/g, "+").replace(/_/g, "/");
  const padded = raw + "=".repeat((4 - raw.length % 4) % 4);
  return Uint8Array.from(atob(padded), (c) => c.charCodeAt(0)).buffer;
}

function useIsPhoneOrTablet() {
  const [ok, setOk] = useState(() =>
    typeof window === "undefined" ? true : window.innerWidth <= APP_MAX_WIDTH_PX,
  );
  useEffect(() => {
    const onResize = () => setOk(window.innerWidth <= APP_MAX_WIDTH_PX);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);
  return ok;
}

function MobileTabletGate({ children }: { children: ReactNode }) {
  const ok = useIsPhoneOrTablet();
  const nav = useNavigate();
  if (!ok) {
    return (
      <div className="desktop-block">
        <div className="card" style={{ maxWidth: 420 }}>
          <h1>ไม่รองรับบนจอคอม</h1>
          <p className="muted">
            พอร์ตเปิดได้บนมือถือและแท็บเล็ต ผ่าน LINE
          </p>
          <button className="primary" type="button" onClick={() => nav("/")}>
            กลับ
          </button>
        </div>
      </div>
    );
  }
  return <>{children}</>;
}

function AuthPage({ meta }: { meta: Meta | null }) {
  const nav = useNavigate();
  const [phase, setPhase] = useState<"wait" | "outside" | "signup" | "ready">("wait");
  const [lineToken, setLineToken] = useState<string | null>(null);
  const [acceptTerms, setAcceptTerms] = useState(false);
  const [acceptPrivacy, setAcceptPrivacy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const liffId = meta?.liff_id;
    if (!liffId) {
      setPhase("outside");
      return;
    }
    let cancelled = false;
    const run = async () => {
      if (!window.liff) {
        await new Promise<void>((resolve, reject) => {
          const script = document.createElement("script");
          script.src = "https://static.line-scdn.net/liff/edge/2/sdk.js";
          script.async = true;
          script.onload = () => resolve();
          script.onerror = () => reject(new Error("line_sdk"));
          document.head.appendChild(script);
        });
      }
      const liff = window.liff;
      if (!liff) throw new Error("line_sdk");
      await liff.init({ liffId });
      if (cancelled) return;
      if (!liff.isInClient()) {
        setPhase("outside");
        return;
      }
      if (!liff.isLoggedIn()) {
        liff.login();
        return;
      }
      const token = liff.getIDToken();
      if (!token) {
        setError("line_token");
        setPhase("outside");
        return;
      }
      setLineToken(token);
      try {
        await login({ line_id_token: token });
        if (!cancelled) nav("/app");
      } catch (err) {
        if (cancelled) return;
        const reason = err instanceof Error ? err.message : "error";
        if (reason === "not_registered") setPhase("signup");
        else {
          setError(reason);
          setPhase("ready");
        }
      }
    };
    run().catch((err: unknown) => {
      if (cancelled) return;
      setError(err instanceof Error ? err.message : "error");
      setPhase("outside");
    });
    return () => {
      cancelled = true;
    };
  }, [meta?.liff_id, nav]);

  async function onSignup() {
    if (!lineToken) return;
    if (!acceptTerms || !acceptPrivacy) {
      setError("accept_required");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await signup({
        line_id_token: lineToken,
        accept_terms: acceptTerms,
        accept_privacy: acceptPrivacy,
        terms_version: meta?.terms_version,
        privacy_version: meta?.privacy_version,
      });
      nav("/app");
    } catch (err) {
      setError(err instanceof Error ? err.message : "error");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="shell auth-shell">
      <div className="auth-panel">
        <p className="brand">NormFintech</p>
        <h1 className="auth-title">Partner</h1>
        {phase === "wait" ? <p className="lede">กำลังเปิด LINE…</p> : null}
        {phase === "outside" ? (
          <div className="stack center-copy">
            <p className="lede">เปิดจากแอป LINE เท่านั้น</p>
            {meta?.liff_id ? (
              <p className="lede">
                เข้าสู่ระบบหรือสมัครพาร์ทเนอร์:{" "}
                <a href={`https://miniapp.line.me/${meta.liff_id}`}>ที่นี่</a>
              </p>
            ) : null}
          </div>
        ) : null}
        {phase === "signup" ? (
          <div className="stack">
            <label className="check">
              <input
                type="checkbox"
                checked={acceptTerms}
                onChange={(e) => setAcceptTerms(e.target.checked)}
              />
              <span>
                ยอมรับ <Link to="/terms">ข้อตกลง</Link>
              </span>
            </label>
            <label className="check">
              <input
                type="checkbox"
                checked={acceptPrivacy}
                onChange={(e) => setAcceptPrivacy(e.target.checked)}
              />
              <span>
                รับทราบ <Link to="/privacy">ความเป็นส่วนตัว</Link>
              </span>
            </label>
            {error ? <p className="error">{error}</p> : null}
            <button className="primary" type="button" disabled={busy} onClick={() => void onSignup()}>
              สมัคร
            </button>
          </div>
        ) : null}
        {phase === "ready" && error ? <p className="error">{error}</p> : null}
      </div>
    </div>
  );
}

function DocPage({ title, body }: { title: string; body: string }) {
  return (
    <div className="shell">
      <div className="card">
        <Link to="/">← กลับ</Link>
        <h1 style={{ marginTop: 12 }}>{title}</h1>
        <div className="pre">{body}</div>
      </div>
    </div>
  );
}

function fmtMetric(value: unknown): string {
  if (value == null || value === "") return "—";
  return String(value);
}

function Dashboard() {
  const nav = useNavigate();
  const [card, setCard] = useState<CardPayload | null>(null);
  const [meta, setMeta] = useState<Meta | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [view, setView] = useState<"home" | "deposit" | "kyc" | "positions" | "security" | "preview">(
    "home",
  );
  const [preview, setPreview] = useState<{ code: string; text: string; needs_totp: boolean } | null>(
    null,
  );
  const [totp, setTotp] = useState("");
  const [amountThb, setAmountThb] = useState("");
  const [rateThb, setRateThb] = useState("36");
  const [selectedUsdt, setSelectedUsdt] = useState<number | null>(null);
  const [slip, setSlip] = useState<File | null>(null);
  const [kycRealName, setKycRealName] = useState("");
  const [kycPhone, setKycPhone] = useState("");
  const [kycBank, setKycBank] = useState("");
  const [kycAccount, setKycAccount] = useState("");
  const [kycHolder, setKycHolder] = useState("");
  const [kycToken, setKycToken] = useState<string | null>(null);
  const [totpInfo, setTotpInfo] = useState<{
    secret: string;
    recovery_code: string;
    otpauth_uri: string;
  } | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [busy, setBusySafe] = useState(false);

  async function refresh() {
    const data = await fetchCard();
    setCard(data);
  }

  useEffect(() => {
    fetchMeta()
      .then((m) => {
        setMeta(m);
        if (m.thb_per_usdt) setRateThb(m.thb_per_usdt);
      })
      .catch(() => setMeta(null));
    refresh().catch((err: unknown) => {
      if (err instanceof Error && err.message === "login_required") {
        nav("/");
        return;
      }
      setError(err instanceof Error ? err.message : "error");
    });
  }, [nav]);

  const amountNum = useMemo(() => {
    const n = Number(String(amountThb).replace(/,/g, "").trim());
    return Number.isFinite(n) && n > 0 ? n : null;
  }, [amountThb]);

  const qrSvg = useMemo(() => promptpayQrSvg(amountNum), [amountNum]);

  const quotedUsdtPreview = useMemo(() => {
    const rate = Number(String(rateThb).replace(/,/g, "").trim());
    if (!amountNum || !Number.isFinite(rate) || rate <= 0) return null;
    return (amountNum / rate).toFixed(2);
  }, [amountNum, rateThb]);

  function applyUsdtShortcut(usdt: number) {
    const rate = Number(String(rateThb).replace(/,/g, "").trim());
    if (!Number.isFinite(rate) || rate <= 0) return;
    setSelectedUsdt(usdt);
    setAmountThb(String(Math.round(usdt * rate * 100) / 100));
  }

  const profileText = useMemo(() => {
    if (!card?.profile?.ok) return "อ่านโปรไฟล์ไม่ได้";
    const p = card.profile;
    const lines = ["โปรไฟล์พาร์ทเนอร์", `ชื่อ ${String(p.name || "")}`, `สถานะ ${String(p.status || "")}`];
    if (p.cost != null) lines.push(`ทุน ${String(p.cost)} USDT`);
    if (p.net != null) lines.push(`ยอดสุทธิ ${String(p.net)} USDT`);
    if (p.pnl != null) lines.push(`กำไร ${String(p.pnl)} USDT`);
    return lines.join("\n");
  }, [card]);

  const approval = card?.approval_status || "approved";
  const displayName = String(card?.profile?.name || "พาร์ทเนอร์");

  async function onButton(action: string) {
    setError(null);
    setMessage(null);
    try {
      if (action === "pp:v") {
        await refresh();
        setView("home");
        return;
      }
      if (action === "pp:dep") {
        setView("deposit");
        return;
      }
      if (action === "pp:kyc") {
        setView("kyc");
        return;
      }
      if (action === "pp:pf") {
        setMessage(profileText);
        return;
      }
      if (action === "pp:pos") {
        const pos = await fetchPositions();
        setMessage(pos.text);
        setView("positions");
        return;
      }
      if (action === "pp:lk") {
        setError("มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน");
        return;
      }
      if (action.startsWith("pp:rq:")) {
        const code = action.slice("pp:rq:".length);
        const prev = await previewAction(code);
        setPreview({ code, text: prev.text, needs_totp: prev.needs_totp });
        setView("preview");
        return;
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "error");
    }
  }

  async function onSubmitPreview() {
    if (!preview) return;
    setBusySafe(true);
    try {
      await submitAction(preview.code, preview.needs_totp ? totp : undefined);
      setMessage("ส่งคำขอแล้ว รอแอดมินยืนยัน");
      setPreview(null);
      setTotp("");
      await refresh();
      setView("home");
    } catch (err) {
      setError(err instanceof Error ? err.message : "error");
    } finally {
      setBusySafe(false);
    }
  }

  if (!card && !error) {
    return (
      <div className="shell">
        <p className="muted">กำลังโหลด…</p>
      </div>
    );
  }

  if (card && approval !== "approved") {
    const rejected = approval === "rejected";
    return (
      <div className="shell">
        <div className="card stack">
          <div className="row" style={{ justifyContent: "space-between" }}>
            <h1>{displayName}</h1>
            <button
              type="button"
              onClick={async () => {
                await logout();
                nav("/");
              }}
            >
              ออก
            </button>
          </div>
          <span className={`badge ${rejected ? "badge-danger" : "badge-warn"}`}>
            {rejected ? "ถูกปฏิเสธ" : "รอแอดมินอนุมัติ"}
          </span>
          <p className="muted">
            {rejected
              ? "บัญชีนี้ถูกปฏิเสธการสมัครเว็บ ติดต่อแอดมินหากคิดว่าผิดพลาด"
              : "สมัครแล้ว — ยังใช้พอร์ต ฝาก หรือถอนไม่ได้จนกว่าแอดมินยืนยันใน Telegram"}
          </p>
          {error ? <p className="error">{error}</p> : null}
          <button
            className="primary"
            type="button"
            onClick={() => {
              setError(null);
              refresh().catch((err: unknown) =>
                setError(err instanceof Error ? err.message : "error"),
              );
            }}
          >
            รีเฟรชสถานะ
          </button>
        </div>
      </div>
    );
  }

  const homeActions = card
    ? [
        ...card.buttons.map((btn) => ({
          key: btn.action + btn.text,
          text: btn.text,
          onClick: () => void onButton(btn.action),
        })),
        {
          key: "security",
          text: "ความปลอดภัย (passkey / 2FA)",
          onClick: () => setView("security"),
        },
      ]
    : [];

  return (
    <div className={`shell${view === "home" ? " shell-with-dock" : ""}`}>
      <div className="card dash-head">
        <div className="row dash-head-row">
          <div className="center-copy" style={{ flex: 1 }}>
            <p className="eyebrow">พอร์ตพาร์ทเนอร์</p>
            <h1 style={{ marginBottom: 0 }}>{displayName}</h1>
          </div>
          <button
            type="button"
            onClick={async () => {
              await logout();
              nav("/");
            }}
          >
            ออก
          </button>
        </div>
        <div className="kpi-strip">
          <div className="kpi">
            <span className="kpi-label">ทุน</span>
            <span className="kpi-value">{fmtMetric(card?.profile?.cost)}</span>
          </div>
          <div className="kpi">
            <span className="kpi-label">ยอดสุทธิ</span>
            <span className="kpi-value">{fmtMetric(card?.profile?.net)}</span>
          </div>
          <div className="kpi">
            <span className="kpi-label">กำไร</span>
            <span className="kpi-value">{fmtMetric(card?.profile?.pnl)}</span>
          </div>
        </div>
        {card?.profile?.valuation_pending ? (
          <p className="muted center-copy">กำลังตรวจยอด — ตัวเลขอาจยังไม่ครบ</p>
        ) : null}
        {card ? (
          <details className="card-details">
            <summary>รายละเอียดการ์ด</summary>
            <div className="pre">{card.card_text}</div>
          </details>
        ) : null}
        {error ? <p className="error center-copy">{error}</p> : null}
        {message ? <p className="ok pre center-copy">{message}</p> : null}
      </div>

      {view === "home" && card ? (
        <nav className="dock" aria-label="เมนูพาร์ทเนอร์">
          <div className="dock-grid">
            {homeActions.map((item, idx) => {
              const oddLast = homeActions.length % 2 === 1 && idx === homeActions.length - 1;
              return (
                <button
                  key={item.key}
                  type="button"
                  className={oddLast ? "dock-span" : undefined}
                  onClick={item.onClick}
                >
                  {item.text}
                </button>
              );
            })}
          </div>
        </nav>
      ) : null}

      {view === "deposit" ? (
        <div className="card stack">
          <h2 className="center-copy">แจ้งฝาก (โอนเงินบาท + สลิป)</h2>
          <p className="muted center-copy">
            ยอดในสมุดไม่เพิ่มจาก QR หรือรูปสลิป แอดมินตรวจแล้วจึงบันทึก
            {meta?.min_deposit_usdt ? ` · ฝากขั้นต่ำ ${meta.min_deposit_usdt} USDT` : ""}
          </p>
          <label htmlFor="rate">อัตราแลกเปลี่ยน (บาท ต่อ 1 USDT)</label>
          <input
            id="rate"
            className="field-fill"
            inputMode="decimal"
            placeholder="แตะเพื่อกรอก"
            value={rateThb}
            onChange={(e) => {
              setRateThb(e.target.value);
              setSelectedUsdt(null);
            }}
          />
          <p className="muted chip-label">ทางลัด USDT</p>
          <div className="chip-row">
            {USDT_SHORTCUTS.map((u) => (
              <button
                key={u}
                type="button"
                className={selectedUsdt === u ? "chip active" : "chip"}
                onClick={() => applyUsdtShortcut(u)}
              >
                {u}
              </button>
            ))}
          </div>
          <label htmlFor="thb">จำนวนเงินบาท</label>
          <input
            id="thb"
            className="field-fill"
            inputMode="decimal"
            placeholder="แตะเพื่อกรอก"
            value={amountThb}
            onChange={(e) => {
              setAmountThb(e.target.value);
              setSelectedUsdt(null);
            }}
          />
          {quotedUsdtPreview ? (
            <p className="muted center-copy">อ้างอิง ≈ {quotedUsdtPreview} USDT</p>
          ) : null}
          <div className="qr-box">
            <div
              className="qr-svg"
              dangerouslySetInnerHTML={{ __html: qrSvg }}
            />
            <p className="muted center-copy">
              PromptPay {PROMPTPAY_PHONE_DISPLAY}
              {amountNum ? ` · ${amountNum.toLocaleString("th-TH")} บาท` : " · ใส่ยอดแล้ว QR จะมียอด"}
            </p>
          </div>
          <label htmlFor="slip">ไฟล์สลิป</label>
          <input
            id="slip"
            type="file"
            accept="image/*,application/pdf"
            onChange={(e) => setSlip(e.target.files?.[0] || null)}
          />
          <div className="row">
            <button
              className="primary"
              type="button"
              disabled={busy || !slip}
              onClick={async () => {
                if (!slip) return;
                setBusySafe(true);
                setError(null);
                try {
                  const out = await deposit(amountThb, slip, rateThb);
                  setMessage(`ส่งสลิปแล้ว · อ้างอิง ≈ ${out.quoted_usdt} USDT · รอแอดมิน`);
                  setView("home");
                  await refresh();
                } catch (err) {
                  setError(err instanceof Error ? err.message : "error");
                } finally {
                  setBusySafe(false);
                }
              }}
            >
              ส่งสลิป
            </button>
            <button type="button" onClick={() => setView("home")}>
              กลับ
            </button>
          </div>
        </div>
      ) : null}

      {view === "kyc" ? (
        <div className="card stack">
          <h2 className="center-copy">ข้อมูลรับเงิน</h2>
          <p className="hint">{KYC_WARNING}</p>
          <label htmlFor="kyc-real">ชื่อจริง</label>
          <input
            id="kyc-real"
            className="field-fill"
            placeholder="แตะเพื่อกรอก"
            value={kycRealName}
            onChange={(e) => {
              setKycRealName(e.target.value);
              setKycToken(null);
            }}
          />
          <label htmlFor="kyc-phone">เบอร์มือถือ</label>
          <input
            id="kyc-phone"
            className="field-fill"
            inputMode="tel"
            placeholder="แตะเพื่อกรอก"
            value={kycPhone}
            onChange={(e) => {
              setKycPhone(e.target.value);
              setKycToken(null);
            }}
          />
          <label htmlFor="kyc-bank">ธนาคาร</label>
          <select
            id="kyc-bank"
            className="field-fill"
            value={kycBank}
            onChange={(e) => {
              setKycBank(e.target.value);
              setKycToken(null);
            }}
          >
            <option value="">เลือกธนาคารไทย</option>
            {BANK_OPTIONS.map((b) => (
              <option key={b.code} value={b.label}>
                {b.label}
              </option>
            ))}
          </select>
          <label htmlFor="kyc-account">เลขบัญชี</label>
          <input
            id="kyc-account"
            className="field-fill"
            inputMode="numeric"
            placeholder="แตะเพื่อกรอก"
            value={kycAccount}
            onChange={(e) => {
              setKycAccount(e.target.value);
              setKycToken(null);
            }}
          />
          <label htmlFor="kyc-holder">ชื่อบัญชี</label>
          <input
            id="kyc-holder"
            className="field-fill"
            placeholder="แตะเพื่อกรอก"
            value={kycHolder}
            onChange={(e) => {
              setKycHolder(e.target.value);
              setKycToken(null);
            }}
          />
          {!kycToken ? (
            <button
              className="primary"
              type="button"
              onClick={async () => {
                setError(null);
                try {
                  const form = buildKycFormText({
                    realName: kycRealName,
                    phone: kycPhone,
                    bankLabel: kycBank,
                    accountNo: kycAccount,
                    holderName: kycHolder,
                  });
                  const out = await kycDraft(form);
                  if (!out.ok) throw new Error((out.errors || []).join(", ") || "kyc_invalid");
                  setKycToken(out.token || null);
                  setMessage("ตรวจข้อมูลแล้ว กดยืนยันเพื่อบันทึก (แก้เองไม่ได้หลังยืนยัน)");
                } catch (err) {
                  setError(err instanceof Error ? err.message : "error");
                }
              }}
            >
              ตรวจข้อมูล
            </button>
          ) : (
            <button
              className="primary"
              type="button"
              onClick={async () => {
                try {
                  await kycConfirm(kycToken);
                  setMessage("บันทึกข้อมูลรับเงินแล้ว");
                  setKycToken(null);
                  setView("home");
                  await refresh();
                } catch (err) {
                  setError(err instanceof Error ? err.message : "error");
                }
              }}
            >
              ยืนยันบันทึก
            </button>
          )}
          <button type="button" onClick={() => setView("home")}>
            กลับ
          </button>
        </div>
      ) : null}

      {view === "preview" && preview ? (
        <div className="card stack">
          <h2 className="center-copy">ยืนยันคำขอ</h2>
          <div className="pre">{preview.text}</div>
          {preview.needs_totp ? (
            <>
              <label htmlFor="totp">รหัส 2FA</label>
              <input id="totp" value={totp} onChange={(e) => setTotp(e.target.value)} inputMode="numeric" />
            </>
          ) : null}
          <div className="row">
            <button className="primary" type="button" disabled={busy} onClick={onSubmitPreview}>
              ส่งคำขอ
            </button>
            <button type="button" onClick={() => setView("home")}>
              ไม่ทำ
            </button>
          </div>
        </div>
      ) : null}

      {view === "security" ? (
        <div className="card stack">
          <h2 className="center-copy">ความปลอดภัย</h2>
          <button
            type="button"
            onClick={async () => {
              setError(null);
              try {
                const opt = await passkeyRegisterOptions();
                const cred = (await navigator.credentials.create({
                  publicKey: {
                    ...opt.publicKey,
                    challenge: fromB64url(opt.publicKey.challenge),
                    user: {
                      ...opt.publicKey.user,
                      id: fromB64url(opt.publicKey.user.id),
                    },
                  },
                })) as PublicKeyCredential | null;
                if (!cred) throw new Error("passkey_cancelled");
                const raw = cred.response as AuthenticatorAttestationResponse;
                await passkeyRegisterFinish({
                  challenge_id: opt.challenge_id,
                  credential: {
                    id: cred.id,
                    rawId: b64url(cred.rawId),
                    type: cred.type,
                    response: {
                      clientDataJSON: b64url(raw.clientDataJSON),
                      attestationObject: b64url(raw.attestationObject),
                    },
                  },
                });
                setMessage("บันทึก passkey แล้ว");
              } catch (err) {
                setError(err instanceof Error ? err.message : "error");
              }
            }}
          >
            ลงทะเบียน passkey บนเครื่องนี้
          </button>
          {!totpInfo ? (
            <button
              type="button"
              onClick={async () => {
                try {
                  const out = await totpSetup();
                  setTotpInfo(out);
                } catch (err) {
                  setError(err instanceof Error ? err.message : "error");
                }
              }}
            >
              ตั้งแอป 2FA
            </button>
          ) : (
            <>
              <p className="muted">สแกนหรือใส่รหัสลับในแอป Authenticator</p>
              <div className="pre">{totpInfo.secret}</div>
              <p className="muted">รหัสกู้คืน (เก็บเอง แสดงครั้งเดียว)</p>
              <div className="pre">{totpInfo.recovery_code}</div>
              <label htmlFor="enable-totp">รหัส 6 หลักจากแอป</label>
              <input id="enable-totp" value={totp} onChange={(e) => setTotp(e.target.value)} />
              <button
                className="primary"
                type="button"
                onClick={async () => {
                  try {
                    await totpEnable(totp);
                    setMessage("เปิด 2FA แล้ว");
                    setTotpInfo(null);
                    setTotp("");
                  } catch (err) {
                    setError(err instanceof Error ? err.message : "error");
                  }
                }}
              >
                ยืนยันเปิด 2FA
              </button>
            </>
          )}
          <button type="button" onClick={() => setView("home")}>
            กลับ
          </button>
        </div>
      ) : null}

      {view === "positions" && message ? (
        <div className="card stack">
          <h2 className="center-copy">ตำแหน่ง</h2>
          <div className="pre">{message}</div>
          <button type="button" onClick={() => setView("home")}>
            กลับ
          </button>
        </div>
      ) : null}
    </div>
  );
}

export function App() {
  const [meta, setMeta] = useState<Meta | null>(null);

  useEffect(() => {
    fetchMeta()
      .then(setMeta)
      .catch(() => setMeta(null));
  }, []);

  return (
    <Routes>
      <Route path="/" element={<AuthPage meta={meta} />} />
      <Route
        path="/app"
        element={
          <MobileTabletGate>
            <Dashboard />
          </MobileTabletGate>
        }
      />
      <Route path="/terms" element={<DocPage title="ข้อตกลงพาร์ทเนอร์" body={TERMS_BODY} />} />
      <Route
        path="/privacy"
        element={<DocPage title="ประกาศความเป็นส่วนตัว" body={PRIVACY_BODY} />}
      />
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}
