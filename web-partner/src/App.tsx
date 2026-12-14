import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, Navigate, Route, Routes, useNavigate, useSearchParams } from "react-router-dom";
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
  setUsername,
  signup,
  submitAction,
  totpEnable,
  totpSetup,
  type CardPayload,
  type Meta,
  type UsernameStatus,
} from "./api";
import { BANK_OPTIONS, buildKycFormText } from "./banks";
import { MAX_DEPOSIT_THB_DEFAULT, canonicalThb } from "./depositAmount";
import { LOCK_TOAST_FALLBACK, dockButtonState } from "./dockButtons";
import { PRIVACY_BODY, buildTerms, type TermsDoc } from "./legal";
import { cooldownRefreshDelay } from "./usernameCooldown";
import { USERNAME_INVALID_CHARS_TH, usernameCharsetOk, usernameHint } from "./usernameRule";
import {
  PROMPTPAY_PHONE_DISPLAY,
  promptpayQrSvg,
} from "./promptpay";

const USDT_SHORTCUTS = [100, 200, 300, 500] as const;
const KYC_WARNING =
  "กรอกข้อมูลจริงเท่านั้น ห้ามใช้บัญชีของคนอื่นหรือบัญชีปลอม บัญชีรับเงินต้องเป็นชื่อของคุณเอง เมื่อกดยืนยันบันทึกแล้วจะแก้ไขเองไม่ได้ ต้องติดต่อแอดมิน";

const DEPOSIT_ERR_TH: Record<string, string> = {
  bad_amount: "จำนวนเงินบาทไม่ถูกต้อง",
  below_min_deposit: "ยอดต่ำกว่าขั้นต่ำที่ระบบรับ",
  kyc_required: "กรอกและยืนยันข้อมูลรับเงินก่อนฝากครั้งแรก",
  request_pending: "มีคำขอค้างอยู่ รอแอดมินยืนยันก่อน",
  deposit_pending: "มีฝากค้างอยู่ รอแอดมินยืนยันก่อน",
  bad_slip_type: "ไฟล์สลิปต้องเป็นรูปหรือ PDF",
  bad_slip_size: "ไฟล์สลิปใหญ่เกินไป หรือว่าง",
  closed: "พอร์ตปิดแล้ว ไม่สามารถฝากได้",
  pending_approval: "รอแอดมินอนุมัติบัญชีก่อน",
  rejected: "บัญชีถูกปฏิเสธ",
  bad_amount_precision: "ใส่จำนวนบาทได้ไม่เกิน 2 ตำแหน่งทศนิยม",
  above_max_deposit: "ยอดเกินเพดานต่อครั้ง (10,000,000 บาท)",
  quote_used: "เรทนี้ถูกใช้ไปแล้ว กดโหลดเรทใหม่แล้วส่งอีกครั้ง",
  slip_store_failed: "บันทึกสลิปไม่สำเร็จ ยังไม่มีรายการฝาก ลองส่งอีกครั้ง",
};

const USERNAME_ERR_TH: Record<string, string> = {
  invalid_length: "ความยาวชื่อไม่ถูกต้อง",
  invalid_chars: USERNAME_INVALID_CHARS_TH,
  reserved: "ชื่อนี้สงวนไว้",
  taken: "ชื่อนี้ถูกใช้แล้ว",
  unchanged: "ชื่อนี้เป็นชื่อปัจจุบันอยู่แล้ว เปลี่ยนเฉพาะตัวพิมพ์ไม่นับเป็นชื่อใหม่",
  limit_reached: "ตั้งชื่อได้ครบจำนวนแล้ว",
  cooldown: "ยังไม่ถึงเวลาเปลี่ยนชื่อ",
  not_allowed: "ยังตั้งชื่อไม่ได้",
  rate_limited: "ลองใหม่ภายหลัง",
};

function cooldownRemaining(untilMs: number | null): string | null {
  if (untilMs == null) return null;
  const left = untilMs - Date.now();
  if (left <= 0) return null;
  const hours = Math.ceil(left / 3_600_000);
  if (hours >= 48) return `อีกประมาณ ${Math.ceil(hours / 24)} วัน`;
  return `อีกประมาณ ${hours} ชั่วโมง`;
}

function UsernameEditor({
  status,
  busy,
  onSave,
  onCooldownEnded,
}: {
  status: UsernameStatus | undefined;
  busy: boolean;
  onSave: (name: string) => Promise<boolean>;
  onCooldownEnded: () => void;
}) {
  const [value, setValue] = useState("");
  const fired = useRef<number | null>(null);
  const endedRef = useRef(onCooldownEnded);
  endedRef.current = onCooldownEnded;
  useEffect(() => {
    const until = status?.cooldown_until_ms ?? null;
    if (cooldownRefreshDelay(status, Date.now()) == null || until == null || fired.current === until) {
      return;
    }
    let timer = 0;
    const arm = () => {
      const left = cooldownRefreshDelay(status, Date.now());
      if (left == null || fired.current === until) return;
      if (left === 0) {
        fired.current = until;
        endedRef.current();
        return;
      }
      // Re-arm inside the browser timer cap so a long cooldown still fires at expiry.
      timer = window.setTimeout(arm, Math.min(left, 60 * 60 * 1000));
    };
    arm();
    return () => window.clearTimeout(timer);
  }, [status]);
  if (!status?.can_set) {
    const wait = status && status.remaining > 0 ? cooldownRemaining(status.cooldown_until_ms) : null;
    if (!wait) return null;
    return (
      <p className="muted username-box">
        เปลี่ยนชื่อ · {wait}
      </p>
    );
  }
  const title = status.change_count > 0 ? "เปลี่ยนชื่อ" : "ตั้งชื่อผู้ใช้";
  return (
    <form
      className="stack username-box"
      noValidate
      onSubmit={(event) => {
        event.preventDefault();
        void onSave(value).then((saved) => {
          if (saved) setValue("");
        });
      }}
    >
      <label htmlFor="partner-username">{title}</label>
      <input
        id="partner-username"
        value={value}
        maxLength={status.max_len}
        inputMode="text"
        autoComplete="off"
        autoCapitalize="none"
        autoCorrect="off"
        spellCheck={false}
        onChange={(event) => setValue(event.target.value)}
      />
      <p className="muted">{usernameHint(status.min_len, status.max_len)}</p>
      <p className="muted">เปลี่ยนเฉพาะตัวพิมพ์ใหญ่-เล็กไม่นับเป็นชื่อใหม่</p>
      {status.remaining === 1 ? <p className="muted">ตั้งได้ครั้งเดียว</p> : null}
      <button className="primary" type="submit" disabled={busy}>
        บันทึก
      </button>
    </form>
  );
}

function depositErrorTh(raw: string, minUsdt?: number | null): string {
  if (raw === "below_min_deposit" && minUsdt != null) return `ยอดต่ำกว่าขั้นต่ำ ${minUsdt} USDT`;
  return DEPOSIT_ERR_TH[raw] || "ส่งสลิปไม่สำเร็จ ลองใหม่หรือติดต่อแอดมิน";
}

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

function signupErrorMessage(reason: string): string {
  if (reason === "accept_required") return "กรุณาอ่านและยอมรับเงื่อนไขก่อนสมัคร";
  if (reason === "stale_docs") return "เงื่อนไขมีการปรับปรุง กรุณาโหลดหน้าใหม่";
  return reason;
}

function TermsView({ doc }: { doc: TermsDoc }) {
  return (
    <div className="terms-doc">
      <p className="terms-heading">{doc.heading}</p>
      <p className="terms-party">{doc.party}</p>
      {doc.sections.map((section) => (
        <section key={section.title} className="terms-section">
          <h2 className="terms-section-title">{section.title}</h2>
          <ul>
            {section.items.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}

function AuthPage({ meta }: { meta: Meta | null }) {
  const nav = useNavigate();
  const [searchParams] = useSearchParams();
  const previewSignup = import.meta.env.DEV && searchParams.get("preview") === "signup";
  const [phase, setPhase] = useState<"wait" | "outside" | "signup" | "ready">(
    previewSignup ? "signup" : "wait",
  );
  const [lineToken, setLineToken] = useState<string | null>(null);
  const [acceptTerms, setAcceptTerms] = useState(false);
  const [acceptPrivacy, setAcceptPrivacy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const terms = useMemo(() => buildTerms(meta), [meta]);
  // Preview skips LIFF; real signup still needs a LINE token before submit.
  const canSubmit =
    acceptTerms && acceptPrivacy && !busy && (previewSignup || Boolean(lineToken));

  useEffect(() => {
    if (previewSignup) {
      setPhase("signup");
      return;
    }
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
          setError(signupErrorMessage(reason));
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
  }, [meta?.liff_id, nav, previewSignup]);

  async function onSignup() {
    if (previewSignup) return;
    if (!lineToken) return;
    if (!acceptTerms || !acceptPrivacy) {
      setError(signupErrorMessage("accept_required"));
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
      setError(signupErrorMessage(err instanceof Error ? err.message : "error"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="shell auth-shell">
      <div className="auth-panel">
        <img
          className="brand-logo brand-logo-auth"
          src="/logo-round-256.png"
          alt="NormFintech"
          width={72}
          height={72}
        />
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
            <div className="terms-scroll" tabIndex={0}>
              <TermsView doc={terms} />
            </div>
            <label className="check">
              <input
                type="checkbox"
                checked={acceptTerms}
                onChange={(e) => setAcceptTerms(e.target.checked)}
              />
              <span>ฉันได้อ่านและยอมรับเงื่อนไขการเป็นพาร์ทเนอร์ NormFintech ทั้งหมด</span>
            </label>
            <label className="check">
              <input
                type="checkbox"
                checked={acceptPrivacy}
                onChange={(e) => setAcceptPrivacy(e.target.checked)}
              />
              <span>รับทราบประกาศความเป็นส่วนตัว</span>
            </label>
            <details className="privacy-details">
              <summary>อ่านประกาศความเป็นส่วนตัว</summary>
              <div className="pre">{PRIVACY_BODY}</div>
            </details>
            {error ? <p className="error">{error}</p> : null}
            <button
              className="primary"
              type="button"
              disabled={!canSubmit}
              onClick={() => void onSignup()}
            >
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

function TermsPage({ meta }: { meta: Meta | null }) {
  const doc = useMemo(() => buildTerms(meta), [meta]);
  return (
    <div className="shell">
      <div className="card">
        <Link to="/">← กลับ</Link>
        <h1 style={{ marginTop: 12 }}>ข้อตกลงพาร์ทเนอร์</h1>
        <TermsView doc={doc} />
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
  const [selectedUsdt, setSelectedUsdt] = useState<number | null>(null);
  const [slip, setSlip] = useState<File | null>(null);
  const [depositError, setDepositError] = useState<string | null>(null);
  const [kycRealName, setKycRealName] = useState("");
  const [kycPhone, setKycPhone] = useState("");
  const [kycBank, setKycBank] = useState("");
  const [kycAccount, setKycAccount] = useState("");
  const [kycHolder, setKycHolder] = useState("");
  const [kycToken, setKycToken] = useState<string | null>(null);
  const [kycChecking, setKycChecking] = useState(false);
  const kycCheckSeq = useRef(0);
  const dockRef = useRef<HTMLElement | null>(null);
  const [totpInfo, setTotpInfo] = useState<{
    secret: string;
    recovery_code: string;
    otpauth_uri: string;
  } | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [lockNote, setLockNote] = useState<string | null>(null);
  const [busy, setBusySafe] = useState(false);

  // Local time the card (and its quote) arrived. Expiry = this + server-side remaining time,
  // so a device clock that is wrong does not hide the QR forever.
  const [cardReceivedAt, setCardReceivedAt] = useState<number | null>(null);

  async function refresh() {
    const data = await fetchCard();
    setCard(data);
    setCardReceivedAt(Date.now());
    setLockNote(null);
  }

  function onCooldownEnded() {
    refresh().catch((err: unknown) => {
      if (err instanceof Error && err.message === "login_required") {
        nav("/");
        return;
      }
      setError(err instanceof Error ? err.message : "error");
    });
  }

  useEffect(() => {
    fetchMeta()
      .then((m) => setMeta(m))
      .catch(() => setMeta(null));
    refresh().catch((err: unknown) => {
      if (err instanceof Error && err.message === "login_required") {
        nav("/");
        return;
      }
      setError(err instanceof Error ? err.message : "error");
    });
  }, [nav]);

  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 15_000);
    return () => window.clearInterval(id);
  }, []);

  const lockedRate = useMemo(() => {
    const raw = card?.deposit?.thb_per_usdt ?? meta?.thb_per_usdt;
    if (raw == null || String(raw).trim() === "") return null;
    const n = Number(String(raw).replace(/,/g, "").trim());
    return Number.isFinite(n) && n > 0 ? n : null;
  }, [card?.deposit?.thb_per_usdt, meta?.thb_per_usdt]);

  const rateSource = card?.deposit?.source ?? meta?.source ?? null;
  const spreadBps = Number(card?.deposit?.spread_bps ?? meta?.spread_bps ?? 0) || 0;
  const baseRate = card?.deposit?.base_thb_per_usdt ?? meta?.base_thb_per_usdt ?? null;
  const quoteExpiresLocal = useMemo(() => {
    const gate = card?.deposit;
    if (!gate || cardReceivedAt == null) return null;
    let remaining: number | null = null;
    if (gate.expires_at_ms != null && gate.server_now_ms != null) {
      remaining = Number(gate.expires_at_ms) - Number(gate.server_now_ms);
    } else if (gate.ttl_ms != null) {
      remaining = Number(gate.ttl_ms);
    }
    if (remaining == null || !Number.isFinite(remaining)) return null;
    return cardReceivedAt + Math.max(0, remaining);
  }, [card?.deposit, cardReceivedAt]);
  const quoteExpired = quoteExpiresLocal != null && nowMs >= quoteExpiresLocal;
  const quoteMinutesLeft =
    quoteExpiresLocal != null && !quoteExpired
      ? Math.max(1, Math.ceil((quoteExpiresLocal - nowMs) / 60_000))
      : null;

  const maxDepositThb = useMemo(() => {
    const n = Number(card?.deposit?.max_deposit_thb ?? "");
    return Number.isFinite(n) && n > 0 ? n : MAX_DEPOSIT_THB_DEFAULT;
  }, [card?.deposit?.max_deposit_thb]);

  // Same rules as the server: <= 2 decimals and <= the ceiling. QR, preview and POST use this.
  const amountCheck = useMemo(() => canonicalThb(amountThb, maxDepositThb), [amountThb, maxDepositThb]);
  const amountNum = amountCheck.ok ? amountCheck.thb : null;

  const quotedUsdtPreview = useMemo(() => {
    if (!amountNum || lockedRate == null) return null;
    return amountNum / lockedRate;
  }, [amountNum, lockedRate]);

  const minDepositUsdt = useMemo(() => {
    const fromCard = card?.deposit?.min_deposit_usdt;
    const raw = fromCard || meta?.min_deposit_usdt || "";
    const n = Number(raw);
    return Number.isFinite(n) && n > 0 ? n : null;
  }, [card?.deposit?.min_deposit_usdt, meta?.min_deposit_usdt]);

  const canShowQr = useMemo(() => {
    if (quoteExpired || !amountCheck.ok) return false;
    if (lockedRate == null || quotedUsdtPreview == null || minDepositUsdt == null) return false;
    if (quotedUsdtPreview < minDepositUsdt) return false;
    const gate = card?.deposit;
    if (!gate) return false;
    return gate.active && !gate.kyc_required && !gate.request_pending;
  }, [quoteExpired, amountCheck.ok, lockedRate, quotedUsdtPreview, minDepositUsdt, card?.deposit]);

  const qrSvg = useMemo(
    () => (canShowQr && amountNum != null ? promptpayQrSvg(amountNum) : null),
    [canShowQr, amountNum],
  );

  function applyUsdtShortcut(usdt: number) {
    if (lockedRate == null || quoteExpired) return;
    setSelectedUsdt(usdt);
    // Round THB up so the server (which rounds USDT down) never lands below the shortcut.
    setAmountThb(String(Math.ceil(usdt * lockedRate * 100 - 1e-6) / 100));
  }

  useEffect(() => {
    if (view !== "home") return;
    const el = dockRef.current;
    if (!el) return;
    const apply = () => {
      document.documentElement.style.setProperty("--dock-h", `${el.offsetHeight}px`);
    };
    apply();
    const ro = new ResizeObserver(apply);
    ro.observe(el);
    return () => {
      ro.disconnect();
      document.documentElement.style.removeProperty("--dock-h");
    };
  }, [view, card?.buttons, lockNote]);

  useEffect(() => {
    setLockNote(null);
  }, [view]);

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
    setLockNote(null);
    try {
      if (action === "pp:v") {
        await refresh();
        setView("home");
        return;
      }
      if (action === "pp:dep") {
        await refresh();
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
        setLockNote("มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน");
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

  function onLockedTap(lockToast: string | null) {
    setError(null);
    setMessage(null);
    setLockNote(lockToast || LOCK_TOAST_FALLBACK);
  }

  async function onSaveUsername(name: string): Promise<boolean> {
    if (name.trim() && !usernameCharsetOk(name)) {
      setError(USERNAME_INVALID_CHARS_TH);
      setMessage(null);
      return false;
    }
    setBusySafe(true);
    setError(null);
    setMessage(null);
    try {
      await setUsername(name);
      setMessage("บันทึกชื่อผู้ใช้แล้ว");
      await refresh();
      return true;
    } catch (err) {
      const code = err instanceof Error ? err.message : "";
      setError(USERNAME_ERR_TH[code] || "บันทึกชื่อไม่สำเร็จ");
      return false;
    } finally {
      setBusySafe(false);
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
          {card ? (
            <UsernameEditor
              status={card.username}
              busy={busy}
              onSave={onSaveUsername}
              onCooldownEnded={onCooldownEnded}
            />
          ) : null}
          {error ? <p className="error">{error}</p> : null}
          {message ? <p className="ok">{message}</p> : null}
          <button
            className="primary"
            type="button"
            onClick={() => {
              setError(null);
              setLockNote(null);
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
        ...card.buttons.map((btn) => {
          const choice = dockButtonState(btn);
          return {
            key: choice.key,
            text: choice.text,
            locked: choice.locked,
            onClick: () => {
              if (choice.locked) {
                onLockedTap(choice.lockToast);
                return;
              }
              void onButton(choice.action);
            },
          };
        }),
        {
          key: "security",
          text: "ความปลอดภัย (passkey / 2FA)",
          locked: false,
          onClick: () => {
            setLockNote(null);
            setView("security");
          },
        },
      ]
    : [];

  return (
    <div className={`shell${view === "home" ? " shell-with-dock" : ""}`}>
      <div className="card dash-head">
        <div className="row dash-head-row">
          <div className="center-copy" style={{ flex: 1 }}>
            <img
              className="brand-logo brand-logo-dash"
              src="/logo-round-256.png"
              alt="NormFintech"
              width={48}
              height={48}
            />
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
        {card ? (
          <UsernameEditor
            status={card.username}
            busy={busy}
            onSave={onSaveUsername}
            onCooldownEnded={onCooldownEnded}
          />
        ) : null}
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
        <nav ref={dockRef} className="dock" aria-label="เมนูพาร์ทเนอร์">
          <p className="dock-note" role="status" aria-live="polite">
            {lockNote}
          </p>
          <div className="dock-grid">
            {homeActions.map((item, idx) => {
              const oddLast = homeActions.length % 2 === 1 && idx === homeActions.length - 1;
              const className = [item.locked ? "dock-locked" : "", oddLast ? "dock-span" : ""]
                .filter(Boolean)
                .join(" ");
              return (
                <button
                  key={item.key}
                  type="button"
                  className={className || undefined}
                  aria-disabled={item.locked ? true : undefined}
                  aria-label={item.locked ? `${item.text} (ล็อก)` : undefined}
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
            {minDepositUsdt != null ? ` · ฝากขั้นต่ำ ${minDepositUsdt} USDT` : ""}
          </p>
          <label htmlFor="rate">อัตราแลกเปลี่ยน (บาท ต่อ 1 USDT)</label>
          <input
            id="rate"
            className="field-readonly"
            readOnly
            value={lockedRate != null ? String(lockedRate) : "กำลังโหลดเรท…"}
          />
          {rateSource === "env" ? (
            <p className="muted center-copy">⚠️ เรทจากระบบสำรอง (.env) — ตลาดไม่พร้อม</p>
          ) : rateSource === "binance_th" ? (
            <p className="muted center-copy">เรทจาก Binance TH (ask)</p>
          ) : null}
          {spreadBps > 0 ? (
            <p className="muted center-copy">
              รวมสเปรด {spreadBps} bps{baseRate ? ` (ตลาด ${baseRate})` : ""}
            </p>
          ) : null}
          {quoteMinutesLeft != null ? (
            <p className="muted center-copy">ล็อกเรทนี้อีกประมาณ {quoteMinutesLeft} นาที</p>
          ) : null}
          {quoteExpired ? (
            <p className="error center-copy">
              เรทล็อกหมดอายุ — QR ถูกซ่อน โหลดเรทใหม่ได้ (จำนวนบาทไม่เปลี่ยน)
            </p>
          ) : null}
          <p className="muted chip-label">ทางลัด USDT</p>
          <div className="chip-row">
            {USDT_SHORTCUTS.map((u) => (
              <button
                key={u}
                type="button"
                className={selectedUsdt === u ? "chip active" : "chip"}
                disabled={lockedRate == null || quoteExpired}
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
            disabled={lockedRate == null}
            onChange={(e) => {
              setAmountThb(e.target.value);
              setSelectedUsdt(null);
              setDepositError(null);
            }}
          />
          {!amountCheck.ok && amountCheck.reason !== "empty" ? (
            <p className="error center-copy">{depositErrorTh(amountCheck.reason, minDepositUsdt)}</p>
          ) : null}
          {quotedUsdtPreview != null && !quoteExpired ? (
            <p className="muted center-copy">อ้างอิง ≈ {quotedUsdtPreview.toFixed(2)} USDT</p>
          ) : null}
          {card?.deposit?.kyc_required ? (
            <p className="error center-copy">กรอกข้อมูลรับเงินก่อน จึงจะแสดง QR และส่งสลิปได้</p>
          ) : null}
          {card?.deposit?.request_pending ? (
            <p className="error center-copy">มีคำขอค้างอยู่ รอแอดมินยืนยันก่อนฝากใหม่</p>
          ) : null}
          {qrSvg ? (
            <div className="qr-box">
              <div className="qr-svg" dangerouslySetInnerHTML={{ __html: qrSvg }} />
              <p className="muted center-copy">
                PromptPay {PROMPTPAY_PHONE_DISPLAY}
                {amountNum ? ` · ${amountNum.toLocaleString("th-TH")} บาท` : ""}
              </p>
            </div>
          ) : (
            <p className="muted center-copy">
              {lockedRate == null
                ? "รอเรทจากระบบ…"
                : quoteExpired
                  ? "กดโหลดเรทใหม่เพื่อแสดง QR อีกครั้ง"
                  : "ใส่ยอดถึงขั้นต่ำ และผ่านเงื่อนไขฝากแล้ว QR จะปรากฏ"}
            </p>
          )}
          {quoteExpired ? (
            <button
              type="button"
              className="primary"
              disabled={busy}
              onClick={async () => {
                setBusySafe(true);
                try {
                  await refresh();
                  setNowMs(Date.now());
                } catch (err) {
                  setDepositError(depositErrorTh(err instanceof Error ? err.message : "error", minDepositUsdt));
                } finally {
                  setBusySafe(false);
                }
              }}
            >
              โหลดเรทใหม่
            </button>
          ) : null}
          <label htmlFor="slip">ไฟล์สลิป</label>
          <input
            id="slip"
            type="file"
            accept="image/*,application/pdf"
            disabled={lockedRate == null}
            onChange={(e) => setSlip(e.target.files?.[0] || null)}
          />
          {quoteExpired || !card?.deposit?.quote_token ? (
            <p className="muted center-copy">
              ถ้าโอนแล้วและส่งสลิปตอนนี้ ระบบจะคำนวณเรทใหม่ตอนส่ง (จำนวนบาทไม่เปลี่ยน)
            </p>
          ) : null}
          <div className="row">
            <button
              className="primary"
              type="button"
              disabled={busy || !slip || lockedRate == null}
              onClick={async () => {
                if (!slip || lockedRate == null) return;
                setBusySafe(true);
                setDepositError(null);
                try {
                  if (!amountCheck.ok) {
                    setDepositError(depositErrorTh(amountCheck.reason === "empty" ? "bad_amount" : amountCheck.reason, minDepositUsdt));
                    return;
                  }
                  // The server decides whether the quote is still valid.
                  const out = await deposit(amountCheck.text, slip, card?.deposit?.quote_token);
                  setMessage(
                    out.quote_revalidated
                      ? `ส่งสลิปแล้ว · เรทถูกคำนวณใหม่เป็น ${out.thb_per_usdt ?? "?"} บาท/USDT (เรทล็อกหมดอายุหรือใช้ไปแล้ว) · อ้างอิง ≈ ${out.quoted_usdt} USDT · รอแอดมิน`
                      : `ส่งสลิปแล้ว · เรท ${out.thb_per_usdt ?? "?"} บาท/USDT · อ้างอิง ≈ ${out.quoted_usdt} USDT · รอแอดมิน`,
                  );
                  setView("home");
                  await refresh();
                } catch (err) {
                  setDepositError(depositErrorTh(err instanceof Error ? err.message : "error", minDepositUsdt));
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
          {depositError ? <p className="error">{depositError}</p> : null}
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
            disabled={kycChecking}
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
            disabled={kycChecking}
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
            disabled={kycChecking}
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
            disabled={kycChecking}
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
            disabled={kycChecking}
            onChange={(e) => {
              setKycHolder(e.target.value);
              setKycToken(null);
            }}
          />
          {!kycToken ? (
            <button
              className="primary"
              type="button"
              disabled={kycChecking}
              onClick={async () => {
                setError(null);
                const seq = ++kycCheckSeq.current;
                setKycChecking(true);
                try {
                  const form = buildKycFormText({
                    realName: kycRealName,
                    phone: kycPhone,
                    bankLabel: kycBank,
                    accountNo: kycAccount,
                    holderName: kycHolder,
                  });
                  const out = await kycDraft(form);
                  if (seq !== kycCheckSeq.current) return;
                  if (!out.ok) {
                    throw new Error((out.errors || []).join(" · ") || "ข้อมูลไม่ถูกต้อง");
                  }
                  setKycToken(out.token || null);
                  setMessage("ตรวจข้อมูลแล้ว กดยืนยันเพื่อบันทึก (แก้เองไม่ได้หลังยืนยัน)");
                } catch (err) {
                  if (seq !== kycCheckSeq.current) return;
                  setKycToken(null);
                  setError(err instanceof Error ? err.message : "error");
                } finally {
                  if (seq === kycCheckSeq.current) setKycChecking(false);
                }
              }}
            >
              {kycChecking ? "กำลังตรวจ…" : "ตรวจข้อมูล"}
            </button>
          ) : (
            <button
              className="primary"
              type="button"
              disabled={kycChecking}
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
      <Route path="/terms" element={<TermsPage meta={meta} />} />
      <Route
        path="/privacy"
        element={<DocPage title="ประกาศความเป็นส่วนตัว" body={PRIVACY_BODY} />}
      />
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}
