## Summary
- Record the owner decision to keep Jarvise as the trading core (option C). NautilusTrader, Freqtrade, Hummingbot, ccxt, and MetaTrader5-Docker stay research overlays and are not added to compose.
- Note that the OpenClaw Control UI stores its gateway token per browser origin, that Tailscale bind needs `docker-compose.prod.yml`, and that agent `identity` must stay an object.

## Test plan
- [ ] Read `docs/research/2026-10-07-mt5-docker-and-base-strategy.md` and the new `PROJECT_CONTEXT.md` §5.1 paragraph.
- [ ] Confirm `AGENTS.md` does not contain gateway tokens or other secrets.
- [ ] CI on the PR (docs-only; no runtime change).
