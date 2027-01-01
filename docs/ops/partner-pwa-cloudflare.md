# Partner PWA on Cloudflare (normfintech.cloud)

Cloudflare dashboard: [normfintech.cloud](https://dash.cloudflare.com/19ae2d98720acc1a945cc44d5af54f47/normfintech.cloud)

Account id (dashboard path): `19ae2d98720acc1a945cc44d5af54f47`

## What goes where

| Piece | Where |
| --- | --- |
| Static PWA (`web-partner/dist`) | Cloudflare Pages project bound to `normfintech.cloud` |
| Partner API `/api/partner/*` | VPS Jarvise `web` service via Cloudflare Tunnel |
| Partner SQLite ledger | VPS only (`JARVISE_DB`) — never D1 |

Do not expose the Ops Command Dashboard, Basic Auth routes, or the public Docker port of `web` beyond the tunnel hostname used for `/api/partner`.

## DNS import (empty Cloudflare zone)

Live NS are already Cloudflare (`cass` / `rayden`). An export that only has SOA/NS will not serve a website until A/AAAA/CNAME exist.

Ready-to-import BIND file: [`normfintech.cloud.dns.bind.txt`](normfintech.cloud.dns.bind.txt)

1. Create Pages project `normfintech` with production branch `main` (or edit the `*.pages.dev` targets in that file).
2. Cloudflare dashboard → [DNS Records](https://dash.cloudflare.com/19ae2d98720acc1a945cc44d5af54f47/normfintech.cloud/dns/records) → **Import and Export** → upload the BIND file → keep proxy on.
3. Or skip the file and let Pages **Custom domains** create the apex/`www` records after deploy.

Do not edit Hostinger hPanel DNS while NS point at Cloudflare — those changes are inert.

## Pages

After CI passes on `main`, job `deploy-partner-pages` in `.github/workflows/deploy.yml` builds `web-partner` and deploys `web-partner/dist` to Cloudflare Pages at the SHA CI tested.

Pages project `normfintech` must already exist with production branch `main`. Otherwise `wrangler pages deploy --branch main` creates a preview. If the project is Git-integrated, disable Cloudflare automatic production builds so they cannot bypass this CI gate.

When `main` has moved past the tested SHA, the job prints a notice and exits 0 without uploading. If Pages is stale, check the latest main run or use the manual fallback. A failed or unreadable `git ls-remote` fails the job and does not upload.

Required repository secrets:

- `CLOUDFLARE_API_TOKEN` — scoped token: Account > Cloudflare Pages > Edit only
- `CLOUDFLARE_ACCOUNT_ID`

Optional repository variables:

- `PARTNER_API_BASE` — build-time `VITE_PARTNER_API_BASE`. An empty value falls back to `https://partner-api.normfintech.cloud`, the same default as an unset variable
- `CLOUDFLARE_PAGES_PROJECT` — Pages project name (default `normfintech`)

The deploy fails with a clear error when either secret is missing. It does not print secret values.

Manual fallback:

1. Build with the API origin inlined: `(cd web-partner && npm ci && VITE_PARTNER_API_BASE=https://partner-api.normfintech.cloud npm run build)`
2. Upload with `npx wrangler@4 pages deploy web-partner/dist --project-name normfintech --branch main` (Cloudflare dashboard Direct Upload only if the project is not Git-integrated)
3. Custom domain `normfintech.cloud` (and `www` if desired)

## Tunnel (API only)

1. On the VPS, run `cloudflared` as a service pointing a public hostname (for example `partner-api.normfintech.cloud`) to `http://127.0.0.1:8080` or the compose `web` upstream that is not published on the public IPv4
2. Cloudflare DNS CNAME for that hostname → tunnel
3. Optional: Cloudflare Access or WAF rate limits on `/api/partner/signup`

Env on VPS `web` / jobs (owner edits `.env`; agents only name keys):

- `JARVISE_PARTNER_WEB_ORIGIN=https://normfintech.cloud`
- `JARVISE_PARTNER_COOKIE_SECURE=true`
- `JARVISE_PARTNER_RP_ID=normfintech.cloud`
- `JARVISE_PARTNER_GOOGLE_CLIENT_ID=` (Google Cloud OAuth Web client; authorized origin `https://normfintech.cloud`)
- `JARVISE_PARTNER_WEB_KEY_PATH=/opt/jarvise/secrets/partner_web.key` (32-byte key, base64)
- `JARVISE_PARTNER_KYC_KEY_PATH=/opt/jarvise/secrets/partner_kyc.key` (32-byte key, base64)
- Host files `secrets/partner_web.key` and `secrets/partner_kyc.key` must exist as regular files before deploy. Web bind-mounts each file alone and does not mount the `secrets/` directory. If the host filenames differ, set compose-only `WEB_PARTNER_WEB_KEY_FILE` and `WEB_PARTNER_KYC_KEY_FILE` (not app settings). See [`secrets-mounts.md`](secrets-mounts.md).
- `JARVISE_PARTNER_THB_PER_USDT=36` (fallback THB/USDT when Binance TH is unreachable; must be 20..80, otherwise 36 is used)
- `JARVISE_PARTNER_FX_SPREAD_BPS=0` (owner deposit spread in basis points, integer 0..500, default 0; values above 500 are capped, invalid means 0; it raises THB/USDT so the partner gets fewer USDT)
- `JARVISE_PARTNER_SLIP_DIR=/opt/jarvise/data/partner-slips`
- `JARVISE_PARTNER_PUBLIC_HOST=partner-api.normfintech.cloud` (optional, web only; empty = off). When set, the web app answers a plain 404 for every path on that Host except `/api/partner/*`, behind the tunnel path rule. Set it only to the exact tunnel hostname. It relies on cloudflared passing the public Host through: check that the `partner-api` ingress rule has no `originRequest.httpHostHeader` override (the tunnel path rule already 404s `/healthz`, so a curl through the tunnel cannot prove this), and that `/api/partner/meta` still answers after setting it.

Passkey RP id must match the Pages hostname. Cookie `SameSite=Lax` works when API is a subdomain of `normfintech.cloud` only if you later share a parent cookie domain; preferred setup is same-site via a Worker that proxies `/api/partner` to the tunnel while Pages serves the SPA on the apex.

## Hard rules

- Live trading stays off
- Partner admin confirm stays on Telegram
- Do not open Ops routes on the public partner hostname
