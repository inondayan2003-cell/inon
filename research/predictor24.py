"""GOLD AI 24H PREDICTOR: research harness (step 1 of the plan).

Question: at 10:00 Israel time (Mon-Thu, Fridays skipped), can data known at that moment predict whether
XAUUSD is higher or lower at 10:00 Israel time the next day?

Every feature is computed the way the Pine v6 indicator will compute it (closed bars only, RMA/EMA as in ta.*),
so whatever survives here can be ported 1:1.

Protocol, fixed before looking at results:
  train   2009-2016   fit models
  valid   2017-2020   choose model, hyper-parameters, feature groups and the NEUTRAL threshold
  test    2021-today  opened once, walk-forward: retrained every January on everything before it (1-day embargo),
                      with the choices frozen on validation.
Baselines: always-long, persistence (yesterday's direction), EMA200 trend, random.
A move smaller than FLAT_ATR x daily ATR is "flat": counted separately, never as a hit or a miss.

Run:  python -m research.predictor24 [--m1 research/cache/xau_m1_all.parquet]
"""
import argparse
import math
from pathlib import Path

import numpy as np
import pandas as pd

IL, NY = "Asia/Jerusalem", "America/New_York"
FLAT_ATR = 0.15
COST = 0.35            # $ per round trip (spread + commission), as in the rest of research/
SPLIT_VALID, SPLIT_TEST = "2017-01-01", "2021-01-01"


# ---------------------------------------------------------------- Pine-equivalent indicators
def ema(x: pd.Series, n: int) -> pd.Series:
    return x.ewm(span=n, adjust=False).mean()


def rma(x: pd.Series, n: int) -> pd.Series:
    return x.ewm(alpha=1 / n, adjust=False).mean()


def rsi(c: pd.Series, n: int = 14) -> pd.Series:
    d = c.diff()
    up, dn = rma(d.clip(lower=0), n), rma((-d).clip(lower=0), n)
    return 100 - 100 / (1 + up / dn)


def atr(h, l, c, n: int = 14) -> pd.Series:
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    return rma(tr, n)


def dmi(h, l, c, n: int = 14):
    up, dn = h.diff(), -l.diff()
    plus = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), h.index)
    minus = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), h.index)
    tr = rma(pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1), n)
    pdi, mdi = 100 * rma(plus, n) / tr, 100 * rma(minus, n) / tr
    adx = rma(100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan), n)
    return pdi, mdi, adx


def macd_hist(c: pd.Series) -> pd.Series:
    m = ema(c, 12) - ema(c, 26)
    return m - ema(m, 9)


def pct_rank(x: pd.Series, n: int) -> pd.Series:
    """ta.percentrank: % of the previous n values that are <= the current one."""
    a = x.to_numpy()
    out = np.full(len(a), np.nan)
    for i in range(n, len(a)):
        out[i] = 100.0 * np.sum(a[i - n:i] <= a[i]) / n
    return pd.Series(out, x.index)


# ---------------------------------------------------------------- bars
def ohlc(m1: pd.DataFrame, key) -> pd.DataFrame:
    g = m1.groupby(key)
    d = g.agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
              n=("close", "size"))
    last = pd.Series(m1.index, index=m1.index).groupby(key).last()
    d["end"] = pd.DatetimeIndex(last.values).tz_localize("UTC") + pd.Timedelta(minutes=1)   # moment the bar is closed
    return d


def bars(m1: pd.DataFrame):
    ny = m1.index.tz_convert(NY).tz_localize(None)
    shifted = ny + pd.Timedelta(hours=7)                       # 17:00 NY = start of the trading day (OANDA/FX)
    day = shifted.normalize()
    d = ohlc(m1, day)
    d = d[d.n >= 600]                                           # full days only
    h4 = ohlc(m1, shifted.floor("4h"))                          # 4H bars anchored to the 17:00 NY session open
    h4 = h4[h4.n >= 60]
    h1 = ohlc(m1, m1.index.floor("1h"))
    h1 = h1[h1.n >= 10]
    h1["end"] = h1.index + pd.Timedelta(hours=1)               # a 1H bar is closed exactly at open + 1h
    return d, h4, h1


# ---------------------------------------------------------------- market structure / liquidity / FVG
def structure(h: np.ndarray, l: np.ndarray, c: np.ndarray, L: int):
    """Confirmed pivots (L left/right, pivot known L bars later). BOS up when close > last unbroken swing high.
    Returns state (+1/-1/0), bars since the last CHOCH (state flip), and HH/HL vs LH/LL sequence (+1/-1/0)."""
    n = len(c)
    state, age, seq = np.zeros(n), np.full(n, 999.0), np.zeros(n)
    sh = sl = np.nan
    st, last_flip = 0, -10 ** 9
    highs, lows = [], []
    for i in range(n):
        j = i - L
        if j >= L:
            w = slice(j - L, j + L + 1)
            if h[j] == h[w].max():
                sh = h[j]
                highs = (highs + [h[j]])[-2:]
            if l[j] == l[w].min():
                sl = l[j]
                lows = (lows + [l[j]])[-2:]
        if not np.isnan(sh) and c[i] > sh:
            if st != 1:
                last_flip = i
            st, sh = 1, np.nan
        elif not np.isnan(sl) and c[i] < sl:
            if st != -1:
                last_flip = i
            st, sl = -1, np.nan
        state[i], age[i] = st, min(i - last_flip, 999)
        if len(highs) == 2 and len(lows) == 2:
            seq[i] = 1 if highs[1] > highs[0] and lows[1] > lows[0] else -1 if highs[1] < highs[0] and lows[1] < lows[0] else 0
    return state, age, seq


def liquidity(h, l, c, atrd, L: int = 5, keep: int = 40, eq_tol: float = 0.10):
    """Untaken swing highs (buy-side liquidity) and lows (sell-side). A sweep = price trades through the level
    and the bar closes back inside. Returns per bar: dist to nearest BSL/SSL (in daily ATR, capped at 5),
    equal highs / equal lows flags, and the sign of the latest sweep in the last 24 bars."""
    n = len(c)
    bsl, ssl = [], []
    d_up, d_dn = np.full(n, 5.0), np.full(n, 5.0)
    eqh, eql, sweep = np.zeros(n), np.zeros(n), np.zeros(n)
    last_sweep, last_sweep_i = 0, -10 ** 9
    for i in range(n):
        j = i - L
        if j >= L:
            w = slice(j - L, j + L + 1)
            if h[j] == h[w].max():
                bsl = (bsl + [h[j]])[-keep:]
            if l[j] == l[w].min():
                ssl = (ssl + [l[j]])[-keep:]
        taken = [x for x in bsl if h[i] > x]
        if taken:
            bsl = [x for x in bsl if h[i] <= x]
            if c[i] < max(taken):
                last_sweep, last_sweep_i = -1, i
        taken = [x for x in ssl if l[i] < x]
        if taken:
            ssl = [x for x in ssl if l[i] >= x]
            if c[i] > min(taken):
                last_sweep, last_sweep_i = 1, i
        a = atrd[i]
        if not np.isfinite(a) or a <= 0:
            continue
        up = [x - c[i] for x in bsl if x >= c[i]]
        dn = [c[i] - x for x in ssl if x <= c[i]]
        d_up[i] = min(min(up) / a, 5.0) if up else 5.0
        d_dn[i] = min(min(dn) / a, 5.0) if dn else 5.0
        sb, ss = sorted(bsl), sorted(ssl)
        eqh[i] = float(any(sb[k + 1] - sb[k] <= eq_tol * a for k in range(len(sb) - 1)))
        eql[i] = float(any(ss[k + 1] - ss[k] <= eq_tol * a for k in range(len(ss) - 1)))
        sweep[i] = last_sweep if i - last_sweep_i < 24 else 0
    return d_up, d_dn, eqh, eql, sweep


def fvg(h, l, c, atrd, min_atr: float = 0.05, near_atr: float = 3.0, keep: int = 60):
    """3-bar fair value gaps on closed bars. Bullish: low[i] > high[i-2]. Fully filled -> removed;
    a close through the far edge turns it into an inverse FVG of the other direction.
    Returns per bar: net count of nearby active gaps (bull below - bear above), whether price sits inside one,
    and the sign of the latest inverse-FVG event in the last 24 bars."""
    n = len(c)
    bull, bear = [], []                     # (bottom, top)
    net, inside, inv = np.zeros(n), np.zeros(n), np.zeros(n)
    last_inv, last_inv_i = 0, -10 ** 9
    for i in range(2, n):
        a = atrd[i]
        if not np.isfinite(a) or a <= 0:
            continue
        nb = []
        for bot, top in bull:
            if l[i] <= bot:
                if c[i] < bot:
                    last_inv, last_inv_i = -1, i
            else:
                nb.append((bot, top))
        bull = nb
        nb = []
        for bot, top in bear:
            if h[i] >= top:
                if c[i] > top:
                    last_inv, last_inv_i = 1, i
            else:
                nb.append((bot, top))
        bear = nb
        if l[i] > h[i - 2] and l[i] - h[i - 2] >= min_atr * a:
            bull = (bull + [(h[i - 2], l[i])])[-keep:]
        if h[i] < l[i - 2] and l[i - 2] - h[i] >= min_atr * a:
            bear = (bear + [(h[i], l[i - 2])])[-keep:]
        nbull = sum(1 for bot, top in bull if c[i] - top <= near_atr * a)
        nbear = sum(1 for bot, top in bear if bot - c[i] <= near_atr * a)
        net[i] = max(-5, min(5, nbull - nbear))
        inside[i] = 1 if any(bot <= c[i] <= top for bot, top in bull) else -1 if any(bot <= c[i] <= top for bot, top in bear) else 0
        inv[i] = last_inv if i - last_inv_i < 24 else 0
    return net, inside, inv


# ---------------------------------------------------------------- dataset
GROUPS = {
    "structure": ["st_d", "st_4h", "st_1h", "seq_d", "choch_d"],
    "liquidity": ["liq_side", "eqh", "eql", "sweep"],
    "fvg": ["fvg_net", "fvg_in", "ifvg"],
    "premium": ["pd"],
    "momentum": ["rsi_d", "macd_d", "c_ema20", "ema20_50", "c_ema200", "adx", "di", "rsi_1h", "c_ema50_1h"],
    "volatility": ["atr_rank", "hv_ratio"],
    "session": ["overnight", "ret1", "ret5"],
    "calendar": ["dow_mon", "dow_tue", "dow_wed"],
}
ALL = [f for g in GROUPS.values() for f in g]


def dataset(m1: pd.DataFrame) -> pd.DataFrame:
    d, h4, h1 = bars(m1)
    # daily context (last COMPLETED trading day)
    d["atr"] = atr(d.high, d.low, d.close)
    d["ema20"], d["ema50"], d["ema200"] = ema(d.close, 20), ema(d.close, 50), ema(d.close, 200)
    d["rsi"], d["macd"] = rsi(d.close), macd_hist(d.close)
    d["pdi"], d["mdi"], d["adx"] = dmi(d.high, d.low, d.close)
    d["atr_rank"] = pct_rank(d.atr, 252)
    lr = np.log(d.close).diff()
    d["hv_ratio"] = lr.rolling(10).std() / lr.rolling(60).std()
    d["hi20"], d["lo20"] = d.high.rolling(20).max(), d.low.rolling(20).min()
    d["st"], d["choch_age"], d["seq"] = structure(d.high.values, d.low.values, d.close.values, 3)
    # 4H / 1H context
    h4["st"] = structure(h4.high.values, h4.low.values, h4.close.values, 3)[0]
    dd = d[["end", "atr"]].rename(columns={"atr": "atrd"}).sort_values("end")
    h1 = h1.reset_index(names="t0")
    h1 = pd.merge_asof(h1.sort_values("end"), dd, on="end", direction="backward").set_index("t0").sort_index()
    h1["rsi"], h1["ema50"] = rsi(h1.close), ema(h1.close, 50)
    hv, lv, cv, av = h1.high.values, h1.low.values, h1.close.values, h1.atrd.values
    h1["st"] = structure(hv, lv, cv, 5)[0]
    h1["d_up"], h1["d_dn"], h1["eqh"], h1["eql"], h1["sweep"] = liquidity(hv, lv, cv, av)
    h1["fvg_net"], h1["fvg_in"], h1["ifvg"] = fvg(hv, lv, cv, av)

    h1_end = h1.set_index("end")
    rows = []
    il_days = pd.date_range(h1.index[0].tz_convert(IL).normalize(), h1.index[-1].tz_convert(IL).normalize(), freq="D")
    for day in il_days:
        if day.weekday() > 3:                                   # Mon-Thu only (Friday skipped, weekend closed)
            continue
        t = day + pd.Timedelta(hours=10)                        # 10:00 Asia/Jerusalem, DST handled by tz
        t_out = t + pd.Timedelta(days=1)
        if t not in h1_end.index or t_out not in h1_end.index:  # need the 1H bar closing exactly at 10:00, both days
            continue
        b = h1_end.loc[t]
        px, out = b.close, h1_end.loc[t_out].close
        pdays = d[d.end <= t]
        p4 = h4[h4.end <= t]
        if len(pdays) < 260 or len(p4) < 50:
            continue
        p = pdays.iloc[-1]
        a = p.atr
        rng = p.hi20 - p.lo20
        rows.append({
            "t": t, "px": px, "out": out, "atr": a, "move": out - px,
            "st_d": p.st, "st_4h": p4.st.iloc[-1], "st_1h": b.st, "seq_d": p.seq,
            "choch_d": p.st if p.choch_age <= 3 else 0.0,
            "liq_side": (b.d_dn - b.d_up) / (b.d_dn + b.d_up), "eqh": b.eqh, "eql": b.eql, "sweep": b.sweep,
            "fvg_net": b.fvg_net, "fvg_in": b.fvg_in, "ifvg": b.ifvg,
            "pd": (px - p.lo20) / rng - 0.5 if rng > 0 else 0.0,
            "rsi_d": (p.rsi - 50) / 50, "macd_d": p.macd / a, "c_ema20": (p.close - p.ema20) / a,
            "ema20_50": (p.ema20 - p.ema50) / a, "c_ema200": (p.close - p.ema200) / a,
            "adx": p.adx / 50, "di": (p.pdi - p.mdi) / 50, "rsi_1h": (b.rsi - 50) / 50, "c_ema50_1h": (px - b.ema50) / a,
            "atr_rank": p.atr_rank / 100, "hv_ratio": p.hv_ratio,
            "overnight": (px - p.close) / a, "ret1": (p.close - pdays.close.iloc[-2]) / a,
            "ret5": (p.close - pdays.close.iloc[-6]) / a,
            "dow_mon": float(day.weekday() == 0), "dow_tue": float(day.weekday() == 1), "dow_wed": float(day.weekday() == 2),
        })
    df = pd.DataFrame(rows).dropna().reset_index(drop=True)
    df["y"] = (df.move > 0).astype(int)
    df["flat"] = df.move.abs() < FLAT_ATR * df.atr
    df["prev_dir"] = np.sign(df.move.shift(1)).fillna(0)       # known at t: yesterday's 24h window ended at t
    return df


# ---------------------------------------------------------------- models
def _std(train: pd.DataFrame, feats):
    mu, sd = train[feats].mean(), train[feats].std().replace(0, 1)
    return lambda x: ((x[feats] - mu) / sd).to_numpy()


def logit(train, test, feats, C=0.1):
    from sklearn.linear_model import LogisticRegression
    z = _std(train, feats)
    m = LogisticRegression(C=C, max_iter=2000).fit(z(train), train.y)
    return m.predict_proba(z(test))[:, 1]


def knn(train, test, feats, k=50):
    """Historical analogs: the k most similar past states (standardized euclidean); p = Laplace-smoothed up-share."""
    z = _std(train, feats)
    A, B, y = z(train), z(test), train.y.to_numpy()
    out = np.empty(len(B))
    for i, v in enumerate(B):
        idx = np.argpartition(((A - v) ** 2).sum(1), k)[:k]
        out[i] = (y[idx].sum() + 1) / (k + 2)
    return out


def gbm(train, test, feats):
    """Not portable to Pine: an upper bound of what flexible ML finds in these features."""
    from sklearn.ensemble import HistGradientBoostingClassifier
    m = HistGradientBoostingClassifier(max_depth=3, learning_rate=0.03, max_iter=200, min_samples_leaf=40,
                                       l2_regularization=1.0, random_state=0)
    return m.fit(train[feats], train.y).predict_proba(test[feats])[:, 1]


def ict_vote(df):
    """Fixed, un-fitted rule score from the requested concepts (no training at all)."""
    s = (df.st_d + df.st_4h + df.st_1h + df.sweep + np.sign(df.fvg_net) - 2 * df.pd
         + np.sign(df.macd_d) + np.sign(df.c_ema200))
    return 1 / (1 + np.exp(-0.35 * s))


# ---------------------------------------------------------------- evaluation
def wilson(k, n, z=1.96):
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return c - h, c + h


def binom_p(k, n, p0=0.5):
    """One-sided P(X >= k) under Binomial(n, p0), normal approximation with continuity correction."""
    if n == 0:
        return float("nan")
    zs = (k - 0.5 - n * p0) / math.sqrt(n * p0 * (1 - p0))
    return 0.5 * math.erfc(zs / math.sqrt(2))


def score(df: pd.DataFrame, p: np.ndarray, thr: float = 0.0, cost: float = COST) -> dict:
    p = np.asarray(p, float)
    d = np.where(p > 0.5 + thr, 1, np.where(p < 0.5 - thr, -1, 0))
    act = d != 0
    flat = df.flat.to_numpy()
    graded = act & ~flat
    hit = (np.sign(df.move.to_numpy()) == d) & graded
    k, n = int(hit.sum()), int(graded.sum())
    lo, hi = wilson(k, n)
    pnl = (d * df.move.to_numpy() - cost)[act]
    base_up = df.y[~flat].mean()                    # hit rate of always-long on the same graded days
    yy = df.y.to_numpy()
    return {"n_days": len(df), "coverage": act.mean(), "n_graded": n, "n_flat_act": int((act & flat).sum()),
            "hit": k / n if n else float("nan"), "ci_lo": lo, "ci_hi": hi, "p_vs50": binom_p(k, n),
            "always_long_hit": base_up, "bull_hit": (hit & (d == 1)).sum() / max(1, (graded & (d == 1)).sum()),
            "bear_hit": (hit & (d == -1)).sum() / max(1, (graded & (d == -1)).sum()),
            "n_bull": int((graded & (d == 1)).sum()), "n_bear": int((graded & (d == -1)).sum()),
            "avg_pnl": pnl.mean() if len(pnl) else float("nan"),
            "pf": pnl[pnl > 0].sum() / max(1e-9, -pnl[pnl < 0].sum()) if len(pnl) else float("nan"),
            "brier": float(np.mean((p - yy) ** 2)), "brier_const": float(np.mean((yy.mean() - yy) ** 2))}


def baselines(df: pd.DataFrame, seed: int = 7) -> dict:
    rng = np.random.default_rng(seed)
    return {"always long": np.full(len(df), 0.51), "persistence": 0.5 + 0.01 * df.prev_dir.to_numpy(),
            "EMA200 trend": 0.5 + 0.01 * np.sign(df.c_ema200.to_numpy()), "random": rng.random(len(df))}


def fmt(name, s):
    return (f"{name:<26} days {s['n_days']:>4}  cov {s['coverage']:5.0%}  graded {s['n_graded']:>4}  "
            f"hit {s['hit']:6.1%} [{s['ci_lo']:5.1%}-{s['ci_hi']:5.1%}]  p {s['p_vs50']:.3f}  "
            f"long-base {s['always_long_hit']:5.1%}  bull {s['bull_hit']:5.1%}/{s['n_bull']:<4} bear {s['bear_hit']:5.1%}/{s['n_bear']:<4}"
            f"  $/trade {s['avg_pnl']:+6.2f}  PF {s['pf']:4.2f}  Brier {s['brier']:.4f} (const {s['brier_const']:.4f})")


def walk_forward(df, model, feats, **kw):
    """Test predictions: for each calendar year in the test span, fit on everything before it (1-day embargo)."""
    test = df[df.t >= pd.Timestamp(SPLIT_TEST, tz=IL)]
    p = pd.Series(np.nan, test.index)
    for y in sorted(test.t.dt.year.unique()):
        start = pd.Timestamp(f"{y}-01-01", tz=IL)
        tr = df[df.t < start - pd.Timedelta(days=1)]
        te = test[test.t.dt.year == y]
        p.loc[te.index] = model(tr, te, feats, **kw)
    return test, p.to_numpy()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--m1", default="research/cache/xau_m1_all.parquet")
    ap.add_argument("--cache", default="research/cache/predictor24_dataset.parquet")
    ap.add_argument("--stage", default="valid", choices=["valid", "test"])
    ap.add_argument("--model", default="logit", choices=["logit", "knn", "gbm"])
    ap.add_argument("--feats", default="all", help="'all' or comma-separated group names")
    ap.add_argument("--C", type=float, default=0.1)
    ap.add_argument("--k", type=int, default=50)
    ap.add_argument("--thr", type=float, default=0.0)
    a = ap.parse_args()
    cache = Path(a.cache)
    if cache.exists():
        df = pd.read_parquet(cache)
    else:
        df = dataset(pd.read_parquet(a.m1))
        df.to_parquet(cache)
    print(f"dataset: {len(df)} prediction days {df.t.iloc[0]:%Y-%m-%d} .. {df.t.iloc[-1]:%Y-%m-%d}; "
          f"flat {df.flat.mean():.1%}; up {df.y.mean():.1%}\n")
    tv, tt = pd.Timestamp(SPLIT_VALID, tz=IL), pd.Timestamp(SPLIT_TEST, tz=IL)
    train, valid = df[df.t < tv - pd.Timedelta(days=1)], df[(df.t >= tv) & (df.t < tt)]
    if a.stage == "valid":
        print(f"== VALIDATION {SPLIT_VALID[:4]}-2020 (train {len(train)} / valid {len(valid)}) ==")
        for name, p in baselines(valid).items():
            print(fmt(name, score(valid, p)))
        print(fmt("ICT vote (unfitted)", score(valid, ict_vote(valid))))
        tried = 0
        for C in (0.01, 0.1, 1.0):
            print(fmt(f"logit C={C}", score(valid, logit(train, valid, ALL, C)))); tried += 1
        for k in (25, 50, 100, 200):
            print(fmt(f"kNN k={k}", score(valid, knn(train, valid, ALL, k)))); tried += 1
        print(fmt("GBM (upper bound)", score(valid, gbm(train, valid, ALL)))); tried += 1
        print("\n-- single feature groups (logit C=0.1) --")
        for g, fs in GROUPS.items():
            print(fmt(f"only {g}", score(valid, logit(train, valid, fs, 0.1)))); tried += 1
        print("\n-- NEUTRAL threshold on logit C=0.1, all features --")
        p = logit(train, valid, ALL, 0.1)
        for thr in (0.0, 0.01, 0.02, 0.03, 0.05):
            print(fmt(f"thr {thr}", score(valid, p, thr))); tried += 1
        print(f"\nconfigurations tried on validation: {tried}")
        return

    # ---- TEST: opened once, with the choice frozen on validation (passed on the command line)
    feats = ALL if a.feats == "all" else [f for g in a.feats.split(",") for f in GROUPS[g]]
    model = {"logit": lambda tr, te, f: logit(tr, te, f, a.C), "knn": lambda tr, te, f: knn(tr, te, f, a.k),
             "gbm": gbm}[a.model]
    test, p = walk_forward(df, model, feats)
    print(f"== TEST {SPLIT_TEST[:4]}-{test.t.iloc[-1]:%Y-%m} walk-forward, model={a.model} feats={a.feats} thr={a.thr} ==")
    print(fmt("MODEL", score(test, p, a.thr)))
    for name, b in baselines(test).items():
        print(fmt(name, score(test, b)))
    print(fmt("ICT vote (unfitted)", score(test, ict_vote(test))))
    print("\n-- by year --")
    for y in sorted(test.t.dt.year.unique()):
        m = (test.t.dt.year == y).to_numpy()
        print(fmt(f"{y}", score(test[m], p[m], a.thr)))
    print("\n-- by regime (60-day trend of the daily close at t, daily ATR rank) --")
    trend = np.sign(test.c_ema200.to_numpy())
    for nm, m in (("price > EMA200", trend > 0), ("price < EMA200", trend < 0),
                  ("high vol (ATR rank > 0.5)", test.atr_rank.to_numpy() > 0.5),
                  ("low vol (ATR rank <= 0.5)", test.atr_rank.to_numpy() <= 0.5)):
        print(fmt(nm, score(test[m], p[m], a.thr)))
    print("\n-- calibration (test) --")
    bins = pd.cut(p, [0, 0.45, 0.48, 0.5, 0.52, 0.55, 1])
    cal = pd.DataFrame({"bin": bins, "p": p, "y": test.y.to_numpy()}).groupby("bin", observed=True).agg(
        n=("y", "size"), mean_p=("p", "mean"), up_rate=("y", "mean"))
    print(cal.to_string())


if __name__ == "__main__":
    main()
