# Hermes Reviewer fixtures (tests/fixtures/reviewer/)

Source: Trader Specialist, 2026-12-14 (Asia/Bangkok). Binance USD-M public klines, closed bars only. No keys, no orders.

- `cards.json`: 7 fixed cards with raw klines (4h 300 bars / 1h 200 bars for the coin and BTC). R1–R4 reject, P1–P2 pass, M1 cannot_assess (no account snapshot for a major). Each card carries `expected_failing` (strict, full set) and `must_fail_user_reported` (subset).
- `cards_probes.json`: 9 extra cards that each fail exactly ONE rule (for example X_adx_min). Used for single-rule mutation tests (matrix B5, B11): disabling that rule must flip reject to pass.
- `gate.py`: the Trader's stdlib reference implementation of the rules (Wilder ADX/DI/ATR 14, fractal swings k=2, range position in percent with 33.0–67.0 inclusive as mid-range, staleness from bar close time).
- `verify.py`: offline check; `python3 verify.py` prints ALL OK.

Caveats (from the Trader README): R1–R4 entry/stop/target are reconstructed from klines (original card text was not recoverable), so their reachable R differs from the numbers Chana checked by hand. Account snapshots are stubs. P1/P2 pass the gate but both hit stop in the following 12 4h bars: passing the gate is not a profit forecast (ผ่าน gate ไม่ได้แปลว่าจะได้กำไร). Forward outcomes are info only, never an oracle.
The full Trader README (Thai) is kept as `README.md` in this folder. The fetch/scan scripts and `_cache` were not copied.
