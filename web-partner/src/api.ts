const API_BASE = (import.meta.env.VITE_PARTNER_API_BASE as string | undefined) || "";

export type Meta = {
  ok: boolean;
  terms_version: string;
  privacy_version: string;
  min_deposit_usdt: string;
  /** Server current THB per 1 USDT (not a secret). */
  thb_per_usdt?: string;
  /** Pre-spread market/env rate. */
  base_thb_per_usdt?: string;
  /** Owner deposit spread in basis points (already included in thb_per_usdt). */
  spread_bps?: number;
  /** `binance_th` or `env` fallback. */
  source?: string;
  google_client_id: string | null;
  liff_id: string | null;
  line_login: boolean;
  /** Portfolio surface is phone/tablet only. Entry is the LINE Mini App. */
  mobile_only: boolean;
  max_width_px: number;
};

export type ApprovalStatus = "pending" | "approved" | "rejected";

export type DepositGate = {
  active: boolean;
  kyc_required: boolean;
  request_pending: boolean;
  min_deposit_usdt: string;
  max_deposit_thb?: string;
  thb_per_usdt?: string;
  base_thb_per_usdt?: string;
  spread_bps?: number;
  source?: string;
  expires_at_ms?: number;
  /** Quote lifetime and the server clock at mint time; the client never trusts its own clock for expiry. */
  ttl_ms?: number;
  server_now_ms?: number;
  quote_token?: string;
};

export type UsernameStatus = {
  change_count: number;
  set_at_ms: number | null;
  can_set: boolean;
  remaining: number;
  cooldown_until_ms: number | null;
  min_len: number;
  max_len: number;
  charset_hint: string;
};

export type CardButton = {
  text: string;
  action: string;
  code?: "cv" | "wd" | "cl";
  display_text?: string;
  locked?: boolean;
  lock_code?: string | null;
  lock_toast?: string | null;
};

export type CardPayload = {
  ok: boolean;
  card_text: string;
  buttons: CardButton[];
  profile: Record<string, unknown>;
  docs: { terms_version: string; privacy_version: string };
  google_client_id: string | null;
  approval_status?: ApprovalStatus;
  deposit?: DepositGate;
  username?: UsernameStatus;
};

export type AuthResult = {
  ok: boolean;
  partner_id: string;
  approval_status?: ApprovalStatus;
};

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${API_BASE}${path}`, {
    credentials: "include",
    ...init,
    headers: {
      ...(init?.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
      ...(init?.headers || {}),
    },
  });
  const data = (await resp.json()) as T & {
    ok?: boolean;
    reason?: string;
    toast?: string;
    errors?: string[];
    detail?: unknown;
  };
  if (!resp.ok) {
    const errors = data.errors;
    if (Array.isArray(errors) && errors.length > 0) {
      throw new Error(errors.join(" · "));
    }
    const toast = data.toast;
    if (typeof toast === "string" && toast.length > 0) {
      throw new Error(toast);
    }
    if (typeof data.reason === "string" && data.reason.length > 0) {
      throw new Error(data.reason);
    }
    // Expired sessions are HTTP 401 with FastAPI `detail`, not `reason`.
    if (resp.status === 401 && data.detail === "login_required") {
      throw new Error("login_required");
    }
    throw new Error(`http_${resp.status}`);
  }
  return data;
}

export function fetchMeta() {
  return call<Meta>("/api/partner/meta");
}

export function signup(body: Record<string, unknown>) {
  return call<AuthResult>("/api/partner/signup", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function login(body: Record<string, unknown>) {
  return call<AuthResult>("/api/partner/login", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function logout() {
  return call<{ ok: boolean }>("/api/partner/logout", { method: "POST", body: "{}" });
}

export function fetchCard() {
  return call<CardPayload>("/api/partner/me");
}

export function setUsername(username: string) {
  return call<{ ok: boolean; username: string; change_count: number; set_at_ms: number | null }>(
    "/api/partner/username",
    { method: "POST", body: JSON.stringify({ username }) },
  );
}

export function fetchPositions() {
  return call<{ ok: boolean; text: string }>("/api/partner/positions");
}

export function previewAction(code: string) {
  return call<{
    ok: boolean;
    text: string;
    code: string;
    kind: string;
    needs_totp: boolean;
  }>("/api/partner/preview", {
    method: "POST",
    body: JSON.stringify({ code }),
  });
}

export function submitAction(code: string, totp?: string) {
  return call<{ ok: boolean; request_id: string }>("/api/partner/submit", {
    method: "POST",
    body: JSON.stringify({ code, totp }),
  });
}

export function deposit(amountThb: string, slip: File, quoteToken?: string) {
  const form = new FormData();
  form.append("amount_thb", amountThb);
  form.append("slip", slip);
  if (quoteToken) form.append("quote_token", quoteToken);
  return call<{
    ok: boolean;
    request_id: string;
    quoted_usdt: string;
    amount_thb?: string;
    thb_per_usdt?: string;
    base_thb_per_usdt?: string;
    spread_bps?: number;
    source?: string;
    quote_revalidated?: boolean;
    requote_reason?: string | null;
  }>("/api/partner/deposit", {
    method: "POST",
    body: form,
  });
}

export function kycDraft(form: string) {
  return call<{ ok: boolean; token?: string; errors?: string[] }>("/api/partner/kyc/draft", {
    method: "POST",
    body: JSON.stringify({ form }),
  });
}

export function kycConfirm(token: string) {
  return call<{ ok: boolean }>("/api/partner/kyc/confirm", {
    method: "POST",
    body: JSON.stringify({ token }),
  });
}

export function totpSetup() {
  return call<{
    ok: boolean;
    secret: string;
    otpauth_uri: string;
    recovery_code: string;
  }>("/api/partner/totp/setup", { method: "POST", body: "{}" });
}

export function totpEnable(totp: string) {
  return call<{ ok: boolean }>("/api/partner/totp/enable", {
    method: "POST",
    body: JSON.stringify({ totp }),
  });
}

export function passkeyRegisterOptions() {
  return call<{
    ok: boolean;
    challenge_id: string;
    publicKey: Omit<PublicKeyCredentialCreationOptions, "challenge" | "user"> & {
      challenge: string;
      user: Omit<PublicKeyCredentialUserEntity, "id"> & { id: string };
    };
  }>(
    "/api/partner/passkey/register/options",
    { method: "POST", body: "{}" },
  );
}

export function passkeyLoginOptions() {
  return call<{
    ok: boolean;
    challenge_id: string;
    publicKey: Omit<PublicKeyCredentialRequestOptions, "challenge" | "allowCredentials"> & {
      challenge: string;
      allowCredentials: [];
    };
  }>("/api/partner/passkey/login/options", { method: "POST", body: "{}" });
}

export function passkeyLoginFinish(body: Record<string, unknown>) {
  return call<AuthResult>("/api/partner/passkey/login/finish", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function passkeyRegisterFinish(body: Record<string, unknown>) {
  return call<{ ok: boolean }>("/api/partner/passkey/register/finish", {
    method: "POST",
    body: JSON.stringify(body),
  });
}
