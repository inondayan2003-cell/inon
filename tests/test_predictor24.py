"""Checks for the GOLD 24H predictor research engine (the Pine indicator mirrors these definitions).

1. Causality: structure / liquidity / FVG values at bar k are identical whether or not the bars after k exist
   (no lookahead, no repainting of closed-bar values).
2. Timing: exactly one call per day, at 10:00 Asia/Jerusalem, Monday-Thursday only, across DST changes.
3. Expiry: 10:00 local the next day, also when Israel changes clocks overnight (the Pine pExp rule).
"""
import numpy as np
import pandas as pd
import pytest

from research.predictor24 import IL, dataset, fvg, liquidity, structure


def _walk(n, seed=1):
    rng = np.random.default_rng(seed)
    c = 2000 + np.cumsum(rng.normal(0, 1, n))
    h = c + rng.random(n) * 2
    l = c - rng.random(n) * 2
    return h, l, c


@pytest.mark.parametrize("fn", ["structure", "liquidity", "fvg"])
def test_closed_bar_values_never_change_when_future_bars_arrive(fn):
    h, l, c = _walk(1500)
    atrd = np.full(len(c), 8.0)
    run = {"structure": lambda k: structure(h[:k], l[:k], c[:k], 5),
           "liquidity": lambda k: liquidity(h[:k], l[:k], c[:k], atrd[:k]),
           "fvg": lambda k: fvg(h[:k], l[:k], c[:k], atrd[:k])}[fn]
    full = run(len(c))
    for k in (50, 333, 777, 1200, 1499):
        part = run(k)
        for a, b in zip(full, part):
            np.testing.assert_array_equal(a[:k], b)


def _synthetic_minutes(days=640, seed=3):
    idx = pd.date_range("2024-01-01", periods=days * 1440, freq="1min", tz="UTC")
    ny = idx.tz_convert("America/New_York")
    # FX week: closed from Friday 17:00 NY to Sunday 17:00 NY
    wd, hr = ny.weekday, ny.hour
    open_ = ~((wd == 5) | ((wd == 4) & (hr >= 17)) | ((wd == 6) & (hr < 17)))
    idx = idx[open_]
    rng = np.random.default_rng(seed)
    c = 2000 + np.cumsum(rng.normal(0, 0.3, len(idx)))
    return pd.DataFrame({"open": c, "high": c + 0.1, "low": c - 0.1, "close": c, "volume": 1.0}, index=idx)


def test_one_call_per_day_at_10_israel_mon_to_thu():
    df = dataset(_synthetic_minutes())
    loc = df.t.dt.tz_convert(IL)
    assert len(df) > 50
    assert (loc.dt.hour == 10).all() and (loc.dt.minute == 0).all()
    assert loc.dt.weekday.isin([0, 1, 2, 3]).all()           # no Friday
    assert not loc.dt.date.duplicated().any()                 # one per day
    # both DST regimes are covered (UTC hour 07 in summer, 08 in winter)
    assert set(df.t.dt.tz_convert("UTC").dt.hour) == {7, 8}
    # entry of day N+1 equals the exit of day N when they are consecutive (same 1H bar close)
    nxt = df.t.shift(-1) - df.t <= pd.Timedelta(hours=24)
    np.testing.assert_allclose(df.out[nxt], df.px.shift(-1)[nxt])


def pine_expiry(t: pd.Timestamp) -> pd.Timestamp:
    """Same rule as the Pine code: t + 24h, then shift so the local hour is 10."""
    target = t + pd.Timedelta(hours=24)
    return target + pd.Timedelta(hours=10 - target.tz_convert(IL).hour)


@pytest.mark.parametrize("day", ["2026-03-26", "2026-10-22", "2026-06-10", "2026-12-02"])
def test_expiry_is_10_local_next_day_across_dst(day):
    t = pd.Timestamp(f"{day} 10:00", tz=IL)
    e = pine_expiry(t).tz_convert(IL)
    assert (e.hour, e.minute) == (10, 0)
    assert e.date() == (t + pd.Timedelta(days=1)).date()
