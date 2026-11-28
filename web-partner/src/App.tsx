import { useEffect, useMemo, useState, type FormEvent, type ReactNode } from "react";
import { Link, Navigate, Route, Routes, useNavigate } from "react-router-dom";

function b64url(buf: ArrayBuffer): string {
  const bytes = new Uint8Array(buf);
  let s = "";
  for (let i = 0; i < bytes.length; i += 1) s += String.fromCharCode(bytes[i]!);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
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
import { PRIVACY_BODY, TERMS_BODY } from "./legal";

const MAX_WIDTH = 1024;

function useIsPhoneOrTablet() {
  const [ok, setOk] = useState(() =>
    typeof window === "undefined" ? true : window.innerWidth <= MAX_WIDTH,
  );
  useEffect(() => {
    const onResize = () => setOk(window.innerWidth <= MAX_WIDTH);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);
  return ok;
}

function DesktopGate({ children }: { children: ReactNode }) {
  const ok = useIsPhoneOrTablet();
  if (!ok) {
    return (
      <div className="desktop-block">
        <div className="card" style={{ maxWidth: 420 }}>
          <h1>เปิดบนโทรศัพท์หรือแท็บเล็ต</h1>
          <p className="muted">
            แอปพาร์ทเนอร์รองรับหน้าจอความกว้างไม่เกิน {MAX_WIDTH}px กรุณาเปิด{" "}
            <strong>normfintech.cloud</strong> บนมือถือหรือแท็บเล็ต
          </p>
        </div>
      </div>
    );
  }
  return <>{children}</>;
}

function AuthPage({ meta }: { meta: Meta | null }) {
  const nav = useNavigate();
  const [mode, setMode] = useState<"signup" | "login">("signup");
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [acceptTerms, setAcceptTerms] = useState(false);
  const [acceptPrivacy, setAcceptPrivacy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      if (mode === "signup") {
        if (!acceptTerms || !acceptPrivacy) {
          throw new Error("accept_required");
        }
        await signup({
          name,
          email,
          password,
          accept_terms: acceptTerms,
          accept_privacy: acceptPrivacy,
          terms_version: meta?.terms_version,
          privacy_version: meta?.privacy_version,
        });
      } else {
        await login({ email, password });
      }
      nav("/app");
    } catch (err) {
      setError(err instanceof Error ? err.message : "error");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="shell">
      <div className="card">
        <h1>NormFintech Partner</h1>
        <p className="muted">สมัครแล้วเข้าพอร์ตทันที · ติดตั้งเป็นแอปบนหน้าจอโฮมได้</p>
        <div className="tabs">
          <button
            type="button"
            className={mode === "signup" ? "active" : ""}
            onClick={() => setMode("signup")}
          >
            สมัคร
          </button>
          <button
            type="button"
            className={mode === "login" ? "active" : ""}
            onClick={() => setMode("login")}
          >
            เข้าสู่ระบบ
          </button>
        </div>
        <form className="stack" onSubmit={onSubmit}>
          {mode === "signup" ? (
            <>
              <label htmlFor="name">ชื่อที่แสดง</label>
              <input id="name" value={name} onChange={(e) => setName(e.target.value)} required />
            </>
          ) : null}
          <label htmlFor="email">อีเมล</label>
          <input
            id="email"
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
            autoComplete="username"
          />
          <label htmlFor="password">รหัสผ่าน</label>
          <input
            id="password"
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            minLength={10}
            autoComplete={mode === "signup" ? "new-password" : "current-password"}
          />
          {mode === "signup" ? (
            <>
              <label className="check">
                <input
                  type="checkbox"
                  checked={acceptTerms}
                  onChange={(e) => setAcceptTerms(e.target.checked)}
                />
                <span>
                  ยอมรับ <Link to="/terms">ข้อตกลงพาร์ทเนอร์</Link>
                </span>
              </label>
              <label className="check">
                <input
                  type="checkbox"
                  checked={acceptPrivacy}
                  onChange={(e) => setAcceptPrivacy(e.target.checked)}
                />
                <span>
                  รับทราบ <Link to="/privacy">ประกาศความเป็นส่วนตัว</Link>
                </span>
              </label>
            </>
          ) : null}
          {error ? <p className="error">{error}</p> : null}
          <button className="primary" type="submit" disabled={busy}>
            {mode === "signup" ? "สมัครและเข้าพอร์ต" : "เข้าสู่ระบบ"}
          </button>
        </form>
        <p className="muted" style={{ marginTop: 12 }}>
          ติดตั้งแอป: Android ใช้เมนูติดตั้งแอป · iPhone แชร์แล้วเลือกเพิ่มไปยังหน้าจอโฮม
        </p>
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

function Dashboard() {
  const nav = useNavigate();
  const [card, setCard] = useState<CardPayload | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [view, setView] = useState<"home" | "deposit" | "kyc" | "positions" | "security" | "preview">(
    "home",
  );
  const [preview, setPreview] = useState<{ code: string; text: string; needs_totp: boolean } | null>(
    null,
  );
  const [totp, setTotp] = useState("");
  const [amountThb, setAmountThb] = useState("");
  const [slip, setSlip] = useState<File | null>(null);
  const [kycForm, setKycForm] = useState(
    "ข้อมูลรับเงิน\nชื่อจริง: \nเบอร์: \nธนาคาร: \nเลขบัญชี: \nชื่อบัญชี: ",
  );
  const [kycToken, setKycToken] = useState<string | null>(null);
  const [totpInfo, setTotpInfo] = useState<{
    secret: string;
    recovery_code: string;
    otpauth_uri: string;
  } | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  async function refresh() {
    const data = await fetchCard();
    setCard(data);
  }

  useEffect(() => {
    refresh().catch((err: unknown) => {
      if (err instanceof Error && err.message === "login_required") {
        nav("/");
        return;
      }
      setError(err instanceof Error ? err.message : "error");
    });
  }, [nav]);

  const profileText = useMemo(() => {
    if (!card?.profile?.ok) return "อ่านโปรไฟล์ไม่ได้";
    const p = card.profile;
    const lines = ["โปรไฟล์พาร์ทเนอร์", `ชื่อ ${String(p.name || "")}`, `สถานะ ${String(p.status || "")}`];
    if (p.cost != null) lines.push(`ทุน ${String(p.cost)} USDT`);
    if (p.net != null) lines.push(`ยอดสุทธิ ${String(p.net)} USDT`);
    if (p.pnl != null) lines.push(`กำไร ${String(p.pnl)} USDT`);
    return lines.join("\n");
  }, [card]);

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

  const [busy, setBusySafe] = useState(false);

  if (!card && !error) {
    return (
      <div className="shell">
        <p className="muted">กำลังโหลด…</p>
      </div>
    );
  }

  return (
    <div className="shell">
      <div className="card">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h1>พอร์ตของฉัน</h1>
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
        {card ? <div className="pre">{card.card_text}</div> : null}
        {error ? <p className="error">{error}</p> : null}
        {message ? <p className="ok pre">{message}</p> : null}
        {view === "home" && card ? (
          <div className="stack" style={{ marginTop: 12 }}>
            {card.buttons.map((btn) => (
              <button key={btn.action + btn.text} type="button" onClick={() => onButton(btn.action)}>
                {btn.text}
              </button>
            ))}
            <button type="button" onClick={() => setView("security")}>
              ความปลอดภัย (passkey / 2FA)
            </button>
          </div>
        ) : null}
      </div>

      {view === "deposit" ? (
        <div className="card stack">
          <h2>แจ้งฝาก (โอนเงินบาท + สลิป)</h2>
          <p className="muted">ยอดในสมุดไม่เพิ่มจากรูปสลิป แอดมินตรวจแล้วจึงบันทึก</p>
          <label htmlFor="thb">จำนวนเงินบาท</label>
          <input id="thb" value={amountThb} onChange={(e) => setAmountThb(e.target.value)} />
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
                  const out = await deposit(amountThb, slip);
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
          <h2>ข้อมูลรับเงิน</h2>
          <textarea rows={8} value={kycForm} onChange={(e) => setKycForm(e.target.value)} />
          {!kycToken ? (
            <button
              className="primary"
              type="button"
              onClick={async () => {
                setError(null);
                try {
                  const out = await kycDraft(kycForm);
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
          <h2>ยืนยันคำขอ</h2>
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
          <h2>ความปลอดภัย</h2>
          <button
            type="button"
            onClick={async () => {
              setError(null);
              try {
                const opt = await passkeyRegisterOptions();
                const challengeText = String(opt.publicKey.challenge);
                const cred = (await navigator.credentials.create({
                  publicKey: {
                    ...opt.publicKey,
                    challenge: new TextEncoder().encode(challengeText),
                    user: {
                      ...opt.publicKey.user,
                      id: new TextEncoder().encode(String(opt.publicKey.user.id)),
                    },
                  },
                })) as PublicKeyCredential | null;
                if (!cred) throw new Error("passkey_cancelled");
                const raw = cred.response as AuthenticatorAttestationResponse;
                const publicKey =
                  typeof (raw as unknown as { getPublicKey?: () => ArrayBuffer | null }).getPublicKey ===
                  "function"
                    ? (raw as unknown as { getPublicKey: () => ArrayBuffer | null }).getPublicKey()
                    : null;
                if (!publicKey) throw new Error("passkey_unsupported");
                await passkeyRegisterFinish({
                  challenge_id: opt.challenge_id,
                  credential_id: b64url(cred.rawId),
                  public_key: b64url(publicKey),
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
    <DesktopGate>
      <Routes>
        <Route path="/" element={<AuthPage meta={meta} />} />
        <Route path="/app" element={<Dashboard />} />
        <Route path="/terms" element={<DocPage title="ข้อตกลงพาร์ทเนอร์" body={TERMS_BODY} />} />
        <Route
          path="/privacy"
          element={<DocPage title="ประกาศความเป็นส่วนตัว" body={PRIVACY_BODY} />}
        />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </DesktopGate>
  );
}
