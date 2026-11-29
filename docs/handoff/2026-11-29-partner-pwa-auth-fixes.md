# PR #417 authentication corrections

Owner verdict: **REQUEST CHANGES**. Keep #417 unmerged until independent re-review.

Passkey registration and login now use `webauthn==3.0.1` verification rather than
trusting client-supplied credential IDs or public keys. Verification binds the
challenge, ceremony type, configured frontend origin, RP ID, user presence and
user verification. Login checks the signed assertion, the registered user handle,
and the stored signature counter before issuing a session. Counter verification,
update, and session creation share a write transaction. Login challenges expire,
are consumed once, and must match an HttpOnly browser challenge cookie.

Login options no longer look up an email or return credential IDs. Registration
requires discoverable credentials. The PWA sends the full attestation/assertion
response and decodes base64url challenge/user bytes correctly. A passkey login
button completes that browser flow. Cross-origin embedded ceremonies are refused.

Logout commits session revocation before clearing the cookie. TOTP setup refuses
an enabled factor with `409 totp_already_enabled` and never replaces its secret,
recovery hash or enabled flag. Setup and enable inspect the factor under their
write transactions. Factor replacement/recovery remains unavailable.

Migration 42 changes only web authentication state: add `verified_at_ms`, remove
prototype unverified passkeys, and revoke existing web sessions and challenges.
It runs once, not on ordinary opens. Existing users must sign in again with
email/Google and register a new passkey. It preserves account approvals, TOTP
secrets, legal acceptance records, balances and trading ledgers. No production
database or VPS settings were accessed for this work.

Validation uses temporary databases and a software authenticator with real ECDSA
signatures and CBOR WebAuthn data, with no verifier mocks. Cases include valid
registration/login, bad signature/challenge/origin/RP/type/UP/UV/raw ID/user handle,
embedded origin, replay, expiry, browser/account binding, duplicate IDs, concurrent
counters, zero counters for synced passkeys, captured-cookie logout replay,
TOTP preservation, and one-time migration invalidation. Partner frontend builds
are now included in PR CI.

Local results: 42 auth tests plus 10 database durability tests pass; Partner PWA
build passes; full ruff/format and Linux-targeted mypy pass; the pinned web runtime
dependency audit is clean. Full Linux container validation is recorded separately
when complete. Native Windows full-suite collection is blocked by the existing
POSIX `fcntl` imports in two partner JSON-store test modules.

Independent re-review is pending. Automatic approval review rejected invoking
Claude Sonnet because sending the private auth diff/source to that external
service needs explicit owner approval. No reviewer approval is implied by the
local checks. No merge, deployment, live trading, order, or VPS env change is
authorized by this handoff.

Verifier reference: [registration](https://duo-labs.github.io/py_webauthn/registration.html)
and [authentication](https://duo-labs.github.io/py_webauthn/authentication.html).
