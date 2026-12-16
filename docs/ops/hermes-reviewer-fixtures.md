# Hermes Reviewer fixtures (tests/fixtures/reviewer/)

Provenance: Trader Specialist, 2026-12-14 (Asia/Bangkok). Binance USD-M public klines, closed bars only. No keys and no orders. The folder in this repo is `cards.json`, `cards_probes.json`, `gate.py`, and `README.md`. The Trader's `verify.py` and the fetch scripts (`build_cards.py`, `scan.py`, `diag.py`, `bn_public.py`) were not copied. `gate.py` is the reference implementation and stays verbatim, so Ruff does not format it. Production code is `src/jarvise_review/` and does not import `gate.py`.

## What each file is

- `cards.json`: 7 cards plus raw klines (300 bars of 4h and 200 bars of 1h, for the symbol and for BTC). R1–R4 reject, P1–P2 pass, M1 `cannot_assess` because a major has no account snapshot. Each card stores `expected_failing` (the full set) and `must_fail_user_reported` (the subset Chana named).
- `cards_probes.json`: 9 cards that each fail exactly one rule. The card field `mutation.disable_check` names that rule. Example: `X_adx_min`.
- `gate.py`: stdlib reference (Wilder ADX/DI/ATR 14, fractal swings k=2). Range position is percent. Mid-range is 33.0–67.0 with both edges included. Staleness uses the bar close time. `evaluate(card, disable=...)` is how a mutation turns one rule off.
- `README.md`: the Trader's Thai note, plus a short provenance header added when the files were copied.

## Reconstructed levels

R1–R4 entry, stop, and target were rebuilt from closed klines. The original card text was not recoverable. Entry is the last closed 4h close. Stop is the swing extreme plus or minus 0.30×ATR(1h). Target is the nearest opposing swing plus or minus 0.25×ATR(1h). Their reachable R is therefore not the number Chana checked by hand. Account snapshots are stubs: empty for R1–R3, P1, and P2; R4 has a pending SOL short. P1 and P2 pass the gate and both hit the stop in the following 12 4h bars. That forward path is info only, not an oracle. Passing the gate is not a profit forecast (ผ่าน gate ไม่ได้แปลว่าจะได้กำไร).

## How the tests use them

`tests/review/support.py` loads the JSON. `tests/review/test_bundle.py` builds a bundle with `build_review_bundle` and compares it to the stored card, not to a live call of `gate.py`:

- B1: R1–R4 verdict `reject` and `failing == expected_failing`.
- B2: P1 and P2 verdict `pass`.
- B3: M1 verdict `cannot_assess`, never `pass`.
- B5: each probe fails only `mutation.disable_check`; disabling that one rule flips the verdict to `pass`.
- B14: both `expected_failing` and `must_fail_user_reported` are asserted.
- B13 and B15: percent edges (R4 at 33.3% rejects) and staleness from the close time, using the same cards and the catalog defaults.

A test that needs a different threshold passes catalog overrides into `reviewer_settings(...)`. It does not edit the fixture files.
