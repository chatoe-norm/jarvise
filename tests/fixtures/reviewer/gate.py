#!/usr/bin/env python3
"""Reference implementation of the Jarvise Reviewer MVP gate (Main 4h card).
Pure functions, stdlib only, no network. Input = one card dict (see cards.json), output = verdict dict.
Advice/read-only: this file never touches any account or order API.
"""
from datetime import datetime, timezone, timedelta

MAJORS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "ADAUSDT", "DOGEUSDT", "XRPUSDT"]
DEFAULTS = dict(
    adx_period=14, atr_period=14, adx_min=25.0, adx_rising_bars=3, adx_rising_min=1.0,
    di_gap_min=5.0, local_range_bars=24, local_range_atr_mult=3.0,
    mid_lo=33.0, mid_hi=67.0, opposing_zone_atr=0.5, stop_buffer_atr=0.25,
    tp_before_edge_atr=0.25, min_r_main=1.5, btc_check_atr=0.5, btc_recent_1h_bars=3,
    swing_k=2, zone_lookback_4h=120, btc_res_lookback_4h=60,
    derive_stop_atr=0.30,   # used only when DERIVING a stop for a fixture (a little above the 0.25 minimum)
    min_4h_bars=120, min_1h_bars=40,
)
H4 = 4 * 3600 * 1000
H1 = 3600 * 1000

def bkk(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone(timezone(timedelta(hours=7))).strftime("%Y-%m-%d %H:%M")
def utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")

# kline row = [openTime_ms, open, high, low, close, volume]
def wilder_atr(rows, n=14):
    if len(rows) < n + 1: return None
    tr = []
    for i in range(1, len(rows)):
        h, l, pc = rows[i][2], rows[i][3], rows[i - 1][4]
        tr.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(tr[:n]) / n
    for t in tr[n:]:
        atr = (atr * (n - 1) + t) / n
    return atr

def wilder_adx(rows, n=14):
    """Returns (adx_list, pdi_list, mdi_list), index-aligned to rows; None where undefined."""
    L = len(rows)
    adx = [None] * L; pdi = [None] * L; mdi = [None] * L
    if L < 2 * n + 1: return adx, pdi, mdi
    tr = [0.0] * L; pdm = [0.0] * L; mdm = [0.0] * L
    for i in range(1, L):
        h, l, pc = rows[i][2], rows[i][3], rows[i - 1][4]
        up = h - rows[i - 1][2]; dn = rows[i - 1][3] - l
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0
    s_tr = sum(tr[1:n + 1]); s_p = sum(pdm[1:n + 1]); s_m = sum(mdm[1:n + 1])
    dx = [None] * L
    def put(i):
        pdi[i] = 100 * s_p / s_tr if s_tr else 0.0; mdi[i] = 100 * s_m / s_tr if s_tr else 0.0
        d = pdi[i] + mdi[i]
        dx[i] = 100 * abs(pdi[i] - mdi[i]) / d if d else 0.0
    put(n)
    for i in range(n + 1, L):
        s_tr = s_tr - s_tr / n + tr[i]; s_p = s_p - s_p / n + pdm[i]; s_m = s_m - s_m / n + mdm[i]
        put(i)
    a = sum(dx[n:2 * n]) / n
    adx[2 * n - 1] = a
    for i in range(2 * n, L):
        a = (a * (n - 1) + dx[i]) / n
        adx[i] = a
    return adx, pdi, mdi

def swings(rows, k=2):
    """Confirmed fractal pivots (strict): bar i is a pivot high if high[i] > highs of k bars each side. Only i <= last-k are confirmed."""
    hi, lo = [], []
    for i in range(k, len(rows) - k):
        h = rows[i][2]; l = rows[i][3]
        if all(h > rows[i - j][2] and h > rows[i + j][2] for j in range(1, k + 1)): hi.append((i, h))
        if all(l < rows[i - j][3] and l < rows[i + j][3] for j in range(1, k + 1)): lo.append((i, l))
    return hi, lo

def r6(x):
    return None if x is None else round(x, 6)

def _missing(card, P):
    miss = []
    kl = card.get("klines") or {}
    asof = card.get("as_of_ms")
    sym = card["symbol"]
    def chk(key, minbars, step):
        rows = kl.get(key)
        if not rows or len(rows) < minbars:
            miss.append(f"klines.{key} (need >= {minbars} closed bars, have {0 if not rows else len(rows)})"); return
        last_close = rows[-1][0] + step
        if last_close > asof: miss.append(f"klines.{key} last bar not closed at as_of")
        elif asof - last_close >= step: miss.append(f"klines.{key} stale: last closed bar is more than one bar behind as_of")
    chk("symbol_4h", P["min_4h_bars"], H4); chk("symbol_1h", P["min_1h_bars"], H1)
    if sym != "BTCUSDT":
        chk("btc_4h", P["min_4h_bars"], H4); chk("btc_1h", P["min_1h_bars"], H1)
    if sym in MAJORS and card.get("account_snapshot") is None:
        miss.append("account_snapshot (needed for majors mutex)")
    return miss

def evaluate(card, params=None, disable=()):
    """card: dict with symbol, side ('long'|'short'), as_of_ms, entry, stop, tp, klines{symbol_4h,symbol_1h,btc_4h,btc_1h}, account_snapshot.
    disable: iterable of check ids to skip (used for mutation tests, e.g. disable=('adx_min',))."""
    P = dict(DEFAULTS); P.update(params or {})
    sym, side = card["symbol"], card["side"]
    miss = _missing(card, P)
    if miss:
        return dict(verdict="cannot_assess", missing=miss, failing=[], computed={}, checks={})
    kl = card["klines"]
    s4, s1 = kl["symbol_4h"], kl["symbol_1h"]
    b4, b1 = (s4, s1) if sym == "BTCUSDT" else (kl["btc_4h"], kl["btc_1h"])
    n = P["adx_period"]
    adx, pdi, mdi = wilder_adx(s4, n)
    if adx[-1] is None or adx[-1 - P["adx_rising_bars"]] is None:
        return dict(verdict="cannot_assess", missing=["not enough 4h bars for ADX"], failing=[], computed={}, checks={})
    atr1 = wilder_atr(s1, P["atr_period"])
    entry, stop, tp = card["entry"], card["stop"], card["tp"]
    is_short = side == "short"
    A, pD, mD = adx[-1], pdi[-1], mdi[-1]
    d3 = A - adx[-1 - P["adx_rising_bars"]]
    gap = abs(pD - mD)
    dom_ok = (mD > pD) if is_short else (pD > mD)
    sh, sl = swings(s4, P["swing_k"])
    last_i = len(s4) - 1
    # structure
    struct_ok = False; struct_txt = "need >=2 swing highs and >=2 swing lows"
    if len(sh) >= 2 and len(sl) >= 2:
        hh = sh[-1][1] > sh[-2][1]; hl = sl[-1][1] > sl[-2][1]
        lh = not hh and sh[-1][1] < sh[-2][1]; ll = not hl and sl[-1][1] < sl[-2][1]
        struct_ok = (lh and ll) if is_short else (hh and hl)
        struct_txt = f"swingH {sh[-2][1]}->{sh[-1][1]}, swingL {sl[-2][1]}->{sl[-1][1]}"
    # 1h local range
    w = s1[-P["local_range_bars"]:]
    span = max(r[2] for r in w) - min(r[3] for r in w)
    # range position
    rng_hi = sh[-1][1] if sh else None; rng_lo = sl[-1][1] if sl else None
    pos = None
    if rng_hi is not None and rng_lo is not None and rng_hi > rng_lo:
        pos = 100.0 * (entry - rng_lo) / (rng_hi - rng_lo)  # percent 0..100 (spec rev 4 line 43)
    # opposing edge: nearest confirmed 4h swing beyond entry in trade direction, last N bars
    lb = last_i - P["zone_lookback_4h"]
    if is_short:
        cands = [p for i, p in sl if i >= lb and p < entry]; edge = max(cands) if cands else None
        swing_ext = max([p for i, p in sh[-1:]] + [r[2] for r in s4[-P["swing_k"]:]]) if sh else None
    else:
        cands = [p for i, p in sh if i >= lb and p > entry]; edge = min(cands) if cands else None
        swing_ext = min([p for i, p in sl[-1:]] + [r[3] for r in s4[-P["swing_k"]:]]) if sl else None
    buf = P["tp_before_edge_atr"] * atr1
    if edge is None:
        reach_tp = tp
    else:
        reach_tp = max(tp, edge + buf) if is_short else min(tp, edge - buf)
    risk = (stop - entry) if is_short else (entry - stop)
    reward = (entry - reach_tp) if is_short else (reach_tp - entry)
    reach_r = reward / risk if risk > 0 else None
    edge_dist = None if edge is None else abs(entry - edge)
    stop_beyond = None if swing_ext is None else ((stop - swing_ext) if is_short else (swing_ext - stop))
    # BTC check (long = mirror, assumption)
    btc = dict(applicable=False)
    btc_block = False
    if sym != "BTCUSDT":
        atr_b = wilder_atr(b1, P["atr_period"])
        bsh, bsl = swings(b4, P["swing_k"])
        blast = b1[-1][4]; zone = P["btc_check_atr"] * atr_b
        bl4 = len(b4) - 1 - P["btc_res_lookback_4h"]
        if is_short:
            c = [p for i, p in bsh if i >= bl4 and p >= blast - zone]; lvl = min(c) if c else None
            touched = lvl is not None and any(r[2] >= lvl - zone for r in b1[-P["btc_recent_1h_bars"]:])
            rej = touched and b1[-1][4] < lvl - zone and b1[-1][4] < b1[-1][1]
        else:
            c = [p for i, p in bsl if i >= bl4 and p <= blast + zone]; lvl = max(c) if c else None
            touched = lvl is not None and any(r[3] <= lvl + zone for r in b1[-P["btc_recent_1h_bars"]:])
            rej = touched and b1[-1][4] > lvl + zone and b1[-1][4] > b1[-1][1]
        btc_block = bool(touched and not rej)
        btc = dict(applicable=True, level_4h=r6(lvl), btc_close_1h=blast, atr1h=r6(atr_b), zone=r6(zone),
                   touched_zone_last_bars=bool(touched), rejection_close=bool(rej), blocked=btc_block,
                   state=("no_level_nearby" if lvl is None else ("pressing_no_rejection" if btc_block else ("rejected" if touched else "clear"))),
                   btc_adx_4h=r6(wilder_adx(b4, n)[0][-1]), btc_4h_di_dir=("up" if wilder_adx(b4, n)[1][-1] > wilder_adx(b4, n)[2][-1] else "down"), btc_1h_last_close_change_pct=r6(100*(b1[-1][4]/b1[-4][4]-1)), mirror_assumption=(not is_short))
    # mutex
    mutex = dict(applicable=sym in MAJORS)
    mutex_block = False
    if sym in MAJORS:
        acc = card["account_snapshot"]
        same = [x for x in acc.get("majors_open_or_pending", []) if x["side"] == side]
        mutex_block = len(same) >= 1
        mutex.update(same_side_slots_used=len(same), blocking=[x["symbol"] + ":" + x["kind"] for x in same], blocked=mutex_block)
    c = {}
    def add(cid, ok, value, thr):
        c[cid] = {"pass": (bool(ok) if cid not in disable else True), "value": value, "threshold": thr, "skipped": cid in disable}
    add("adx_min", A >= P["adx_min"], r6(A), f">= {P['adx_min']}")
    add("adx_rising", d3 >= P["adx_rising_min"], r6(d3), f">= +{P['adx_rising_min']} over {P['adx_rising_bars']} bars")
    add("di_gap", dom_ok and gap >= P["di_gap_min"], dict(plus_di=r6(pD), minus_di=r6(mD), gap=r6(gap), dominant_matches_side=dom_ok), f"gap >= {P['di_gap_min']} and dominant DI matches side")
    add("structure", struct_ok, struct_txt, "LH+LL short / HH+HL long on 4h swings")
    add("not_local_range", span > P["local_range_atr_mult"] * atr1, dict(span_24h1=r6(span), atr1h=r6(atr1), span_over_atr=r6(span / atr1)), f"span > {P['local_range_atr_mult']}*ATR1h")
    add("not_mid_range", pos is not None and not (P["mid_lo"] <= pos <= P["mid_hi"]), r6(pos), f"range_pos_pct outside [{P['mid_lo']},{P['mid_hi']}]")
    add("opposing_zone_distance", edge is None or edge_dist >= P["opposing_zone_atr"] * atr1, dict(edge=edge, dist=r6(edge_dist), atr_mult=r6(None if edge is None else edge_dist / atr1)), f">= {P['opposing_zone_atr']}*ATR1h from nearest opposing 4h swing")
    add("stop_beyond_swing", stop_beyond is not None and stop_beyond >= P["stop_buffer_atr"] * atr1 - 1e-12, dict(swing_extreme=swing_ext, stop=stop, beyond=r6(stop_beyond), atr_mult=r6(None if stop_beyond is None else stop_beyond / atr1)), f">= {P['stop_buffer_atr']}*ATR1h beyond swing extreme")
    add("reachable_r", reach_r is not None and reach_r >= P["min_r_main"], r6(reach_r), f">= {P['min_r_main']}")
    add("btc_check", not btc_block, btc.get("state", "n/a"), "BTC not pressing 4h level without rejection close")
    add("majors_mutex", not mutex_block, mutex.get("blocking", "n/a"), "max 1 long + 1 short among majors incl. pending")
    failing = [k for k, v in c.items() if not v["pass"]]
    computed = dict(adx_4h=r6(A), adx_delta3=r6(d3), plus_di=r6(pD), minus_di=r6(mD), di_gap=r6(gap), atr_1h=r6(atr1),
                    range_high=rng_hi, range_low=rng_lo, range_pos=r6(pos), range_pos_pct=r6(pos), range_position_pct=r6(pos), local_range_span=r6(span),
                    opposing_edge=edge, swing_extreme=swing_ext, reachable_tp=r6(reach_tp), risk=r6(risk), reward=r6(reward),
                    reachable_r=r6(reach_r), btc=btc, mutex=mutex)
    return dict(verdict="reject" if failing else "pass", missing=[], failing=failing, computed=computed, checks=c)

def derive_levels(card_like, params=None):
    """Derive stop/tp for a fixture: entry given; stop = swing extreme +/- derive_stop_atr*ATR1h; tp = near opposing 4h swing -/+ 0.25*ATR1h
    (if no opposing swing in lookback: tp = entry -/+ 2*risk). Returns (stop, tp, notes)."""
    P = dict(DEFAULTS); P.update(params or {})
    s4, s1 = card_like["klines"]["symbol_4h"], card_like["klines"]["symbol_1h"]
    atr1 = wilder_atr(s1, P["atr_period"]); sh, sl = swings(s4, P["swing_k"])
    entry = card_like["entry"]; short = card_like["side"] == "short"; last_i = len(s4) - 1
    lb = last_i - P["zone_lookback_4h"]
    if short:
        ext = max([sh[-1][1]] + [r[2] for r in s4[-P["swing_k"]:]]); stop = ext + P["derive_stop_atr"] * atr1
        c = [p for i, p in sl if i >= lb and p < entry]; edge = max(c) if c else None
        tp = (edge + P["tp_before_edge_atr"] * atr1) if edge is not None else entry - 2 * (stop - entry)
    else:
        ext = min([sl[-1][1]] + [r[3] for r in s4[-P["swing_k"]:]]); stop = ext - P["derive_stop_atr"] * atr1
        c = [p for i, p in sh if i >= lb and p > entry]; edge = min(c) if c else None
        tp = (edge - P["tp_before_edge_atr"] * atr1) if edge is not None else entry + 2 * (entry - stop)
    return stop, tp
