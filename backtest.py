from __future__ import annotations
import json
import sys
import time
import urllib.request
from typing import Any, Dict, List, Tuple
import pandas as pd

from utils.indicators import (
    calculate_cmo,
    calculate_ema,
    calculate_tii,
    calculate_vwap_bands,
    classify_market_regime,
)
from strategy_engine import evaluate_entry_signal


def fetch_bybit_klines(symbol: str = "XRPUSDT", interval: str = "15", days: int = 90) -> pd.DataFrame:
    """Fetch historical linear perpetual OHLCV candles from Bybit V5 public API."""
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - (days * 86400 * 1000)
    rows: List[List[Any]] = []
    cursor_end = end_ms

    for _ in range(40):
        url = (
            f"https://api.bytick.com/v5/market/kline?"
            f"category=linear&symbol={symbol}&interval={interval}&limit=1000&end={cursor_end}"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "AlphaScalp-Backtest/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        klist = data.get("result", {}).get("list", [])
        if not klist:
            break
        rows.extend(klist)
        oldest_ts = int(klist[-1][0])
        if oldest_ts <= start_ms:
            break
        cursor_end = oldest_ts - 1

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume", "turnover"])
    df["timestamp"] = df["timestamp"].astype(int)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = df[col].astype(float)
    df = df.drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
    df = df[df["timestamp"] >= start_ms].reset_index(drop=True)
    return df


def run_backtest(
    df: pd.DataFrame,
    cmo_level: float = 60.0,
    use_ema200_filter: bool = True,
    initial_equity: float = 100.0,
    risk_pct: float = 0.015,
    fee_roundtrip_pct: float = 0.00075,
    max_hold_bars: int = 96,
) -> Dict[str, Any]:
    """Simulate strategy_engine signals on historical OHLCV with SL/TP/TimeStop and fees."""
    if len(df) < 220:
        return {"trades": 0, "error": "Insufficient bars"}

    cmo = calculate_cmo(df)
    vwap, vwap_upper, vwap_lower = calculate_vwap_bands(df)
    tii = calculate_tii(df)
    regimes = classify_market_regime(df)
    ema200 = calculate_ema(df, period=200)

    high = df["high"]
    low = df["low"]
    close_prev = df["close"].shift(1)
    tr = pd.concat([high - low, (high - close_prev).abs(), (low - close_prev).abs()], axis=1).max(axis=1)
    atr = tr.rolling(window=14).mean()

    equity = initial_equity
    peak_equity = initial_equity
    max_dd = 0.0
    pnls: List[float] = []
    pos: Dict[str, Any] | None = None

    for i in range(205, len(df)):
        row = df.iloc[i]
        px = float(row["close"])
        hi = float(row["high"])
        lo = float(row["low"])

        if pos is not None:
            bars_held = i - pos["entry_idx"]
            exit_px = None
            if pos["side"] == "BUY":
                if lo <= pos["sl"]:
                    exit_px = pos["sl"]
                elif hi >= pos["tp"]:
                    exit_px = pos["tp"]
            else:
                if hi >= pos["sl"]:
                    exit_px = pos["sl"]
                elif lo <= pos["tp"]:
                    exit_px = pos["tp"]

            if exit_px is None and bars_held >= max_hold_bars:
                exit_px = px

            if exit_px is not None:
                gross = (exit_px - pos["entry"]) * pos["size"] if pos["side"] == "BUY" else (pos["entry"] - exit_px) * pos["size"]
                fees = pos["size"] * pos["entry"] * fee_roundtrip_pct
                net = gross - fees
                equity += net
                pnls.append(net)
                peak_equity = max(peak_equity, equity)
                dd = (peak_equity - equity) / peak_equity if peak_equity > 0 else 0.0
                max_dd = max(max_dd, dd)
                pos = None
            continue

        cur_atr = float(atr.iloc[i] or 0.0)
        cur_cmo = float(cmo.iloc[i] or 0.0)
        cur_tii = float(tii.iloc[i] or 50.0)
        cur_vwap = float(vwap.iloc[i] or px)
        cur_v_up = float(vwap_upper.iloc[i] or px)
        cur_v_lo = float(vwap_lower.iloc[i] or px)
        cur_ema = float(ema200.iloc[i] or px)
        if cur_atr <= 0:
            continue

        regime = str(regimes.iloc[i])
        sig = evaluate_entry_signal(
            close_price=px,
            vwap_val=cur_vwap,
            vwap_upper_val=cur_v_up,
            vwap_lower_val=cur_v_lo,
            ema200_val=cur_ema,
            cmo_val=cur_cmo,
            atr_val=cur_atr,
            regime=regime,
            cmo_upper=cmo_level,
            cmo_lower=-cmo_level,
            use_ema200_filter=use_ema200_filter,
        )
        if sig["entry_side"]:
            sl_dist = abs(px - sig["stop_loss"])
            if sl_dist > 0:
                size = min((equity * risk_pct) / sl_dist, (equity * 5.0) / px)
                pos = {
                    "side": sig["entry_side"],
                    "entry": px,
                    "sl": sig["stop_loss"],
                    "tp": sig["target1"],
                    "size": size,
                    "entry_idx": i,
                }

    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    win_rate = round(len(wins) / len(pnls) * 100.0, 1) if pnls else 0.0
    expectancy = round(sum(pnls) / len(pnls), 4) if pnls else 0.0
    ret_pct = round(((equity - initial_equity) / initial_equity) * 100.0, 2)
    max_dd_pct = round(max_dd * 100.0, 2)
    edge_ok = (pf > 1.3 and max_dd_pct < 10.0 and len(pnls) >= 200)

    return {
        "cmo": cmo_level,
        "ema200_filter": use_ema200_filter,
        "trades": len(pnls),
        "win_rate_pct": win_rate,
        "profit_factor": pf,
        "expectancy_usd": expectancy,
        "net_return_pct": ret_pct,
        "max_dd_pct": max_dd_pct,
        "edge_proven": edge_ok,
    }


def run_trend_backtest(
    df: pd.DataFrame,
    sl_atr_mult: float = 1.5,
    tp_atr_mult: float = 3.0,
    cmo_pullback: float = 20.0,
    initial_equity: float = 100.0,
    risk_pct: float = 0.01,
    fee_roundtrip_pct: float = 0.00075,
    max_hold_bars: int = 96,
) -> Dict[str, Any]:
    """
    Trend-Pullback Strategy (EMA50 vs EMA200 trend + CMO pullback + 2:1 R:R ATR exits).
    """
    if len(df) < 220:
        return {"trades": 0, "error": "Insufficient bars"}

    cmo = calculate_cmo(df)
    ema20 = calculate_ema(df, period=20)
    ema50 = calculate_ema(df, period=50)
    ema200 = calculate_ema(df, period=200)

    high = df["high"]
    low = df["low"]
    close_prev = df["close"].shift(1)
    tr = pd.concat([high - low, (high - close_prev).abs(), (low - close_prev).abs()], axis=1).max(axis=1)
    atr = tr.rolling(window=14).mean()

    equity = initial_equity
    peak_equity = initial_equity
    max_dd = 0.0
    pnls: List[float] = []
    pos: Dict[str, Any] | None = None

    for i in range(205, len(df)):
        row = df.iloc[i]
        px = float(row["close"])
        hi = float(row["high"])
        lo = float(row["low"])

        if pos is not None:
            bars_held = i - pos["entry_idx"]
            exit_px = None
            if pos["side"] == "BUY":
                if lo <= pos["sl"]:
                    exit_px = pos["sl"]
                elif hi >= pos["tp"]:
                    exit_px = pos["tp"]
            else:
                if hi >= pos["sl"]:
                    exit_px = pos["sl"]
                elif lo <= pos["tp"]:
                    exit_px = pos["tp"]

            if exit_px is None and bars_held >= max_hold_bars:
                exit_px = px

            if exit_px is not None:
                gross = (exit_px - pos["entry"]) * pos["size"] if pos["side"] == "BUY" else (pos["entry"] - exit_px) * pos["size"]
                fees = pos["size"] * pos["entry"] * fee_roundtrip_pct
                net = gross - fees
                equity += net
                pnls.append(net)
                peak_equity = max(peak_equity, equity)
                dd = (peak_equity - equity) / peak_equity if peak_equity > 0 else 0.0
                max_dd = max(max_dd, dd)
                pos = None
            continue

        cur_atr = float(atr.iloc[i] or 0.0)
        cur_cmo = float(cmo.iloc[i] or 0.0)
        e20 = float(ema20.iloc[i] or px)
        e50 = float(ema50.iloc[i] or px)
        e200 = float(ema200.iloc[i] or px)
        if cur_atr <= 0:
            continue

        side = None
        if e50 > e200 and px > e200 and px <= e20 and cur_cmo <= -cmo_pullback:
            side = "BUY"
        elif e50 < e200 and px < e200 and px >= e20 and cur_cmo >= cmo_pullback:
            side = "SELL"

        if side:
            sl = px - (sl_atr_mult * cur_atr) if side == "BUY" else px + (sl_atr_mult * cur_atr)
            tp = px + (tp_atr_mult * cur_atr) if side == "BUY" else px - (tp_atr_mult * cur_atr)
            sl_dist = abs(px - sl)
            if sl_dist > 0:
                size = min((equity * risk_pct) / sl_dist, (equity * 5.0) / px)
                pos = {"side": side, "entry": px, "sl": sl, "tp": tp, "size": size, "entry_idx": i}

    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    win_rate = round(len(wins) / len(pnls) * 100.0, 1) if pnls else 0.0
    expectancy = round(sum(pnls) / len(pnls), 4) if pnls else 0.0
    ret_pct = round(((equity - initial_equity) / initial_equity) * 100.0, 2)
    max_dd_pct = round(max_dd * 100.0, 2)
    return {
        "strategy": f"trend_pullback_SL{sl_atr_mult}_TP{tp_atr_mult}_CMO{cmo_pullback}",
        "trades": len(pnls),
        "win_rate_pct": win_rate,
        "profit_factor": pf,
        "expectancy_usd": expectancy,
        "net_return_pct": ret_pct,
        "max_dd_pct": max_dd_pct,
        "edge_proven": (pf > 1.3 and max_dd_pct < 10.0 and len(pnls) >= 200),
    }


def run_donchian_trailing_backtest(
    df: pd.DataFrame,
    donchian_n: int = 20,
    trail_atr_mult: float = 3.0,
    initial_equity: float = 100.0,
    risk_pct: float = 0.01,
    fee_roundtrip_pct: float = 0.00075,
) -> Dict[str, Any]:
    """
    Donchian Channel Breakout + EMA200 Trend Filter + ATR Chandelier Trailing Stop (no fixed TP).
    """
    if len(df) < max(220, donchian_n + 20):
        return {"trades": 0, "error": "Insufficient bars"}

    ema200 = calculate_ema(df, period=200)
    high = df["high"]
    low = df["low"]
    close_prev = df["close"].shift(1)
    tr = pd.concat([high - low, (high - close_prev).abs(), (low - close_prev).abs()], axis=1).max(axis=1)
    atr = tr.rolling(window=14).mean()
    dc_high = high.shift(1).rolling(window=donchian_n).max()
    dc_low = low.shift(1).rolling(window=donchian_n).min()

    equity = initial_equity
    peak_equity = initial_equity
    max_dd = 0.0
    pnls: List[float] = []
    pos: Dict[str, Any] | None = None

    for i in range(max(205, donchian_n + 2), len(df)):
        row = df.iloc[i]
        px = float(row["close"])
        hi = float(row["high"])
        lo = float(row["low"])
        cur_atr = float(atr.iloc[i] or 0.0)
        if cur_atr <= 0:
            continue

        if pos is not None:
            exit_px = None
            if pos["side"] == "BUY":
                if lo <= pos["trail"]:
                    exit_px = pos["trail"]
                else:
                    pos["extreme"] = max(pos["extreme"], hi)
                    pos["trail"] = max(pos["trail"], pos["extreme"] - (trail_atr_mult * cur_atr))
            else:
                if hi >= pos["trail"]:
                    exit_px = pos["trail"]
                else:
                    pos["extreme"] = min(pos["extreme"], lo)
                    pos["trail"] = min(pos["trail"], pos["extreme"] + (trail_atr_mult * cur_atr))

            if exit_px is not None:
                gross = (exit_px - pos["entry"]) * pos["size"] if pos["side"] == "BUY" else (pos["entry"] - exit_px) * pos["size"]
                fees = pos["size"] * pos["entry"] * fee_roundtrip_pct
                net = gross - fees
                equity += net
                pnls.append(net)
                peak_equity = max(peak_equity, equity)
                dd = (peak_equity - equity) / peak_equity if peak_equity > 0 else 0.0
                max_dd = max(max_dd, dd)
                pos = None
            continue

        e200 = float(ema200.iloc[i] or px)
        up_brk = float(dc_high.iloc[i] or px)
        dn_brk = float(dc_low.iloc[i] or px)

        side = None
        if px > up_brk and px > e200:
            side = "BUY"
        elif px < dn_brk and px < e200:
            side = "SELL"

        if side:
            init_sl = px - (trail_atr_mult * cur_atr) if side == "BUY" else px + (trail_atr_mult * cur_atr)
            sl_dist = abs(px - init_sl)
            if sl_dist > 0:
                size = min((equity * risk_pct) / sl_dist, (equity * 5.0) / px)
                pos = {"side": side, "entry": px, "trail": init_sl, "extreme": px, "size": size}

    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    win_rate = round(len(wins) / len(pnls) * 100.0, 1) if pnls else 0.0
    expectancy = round(sum(pnls) / len(pnls), 4) if pnls else 0.0
    ret_pct = round(((equity - initial_equity) / initial_equity) * 100.0, 2)
    max_dd_pct = round(max_dd * 100.0, 2)
    return {
        "strategy": f"donchian_{donchian_n}_trail_{trail_atr_mult}ATR",
        "trades": len(pnls),
        "win_rate_pct": win_rate,
        "profit_factor": pf,
        "expectancy_usd": expectancy,
        "net_return_pct": ret_pct,
        "max_dd_pct": max_dd_pct,
        "edge_proven": (pf > 1.3 and max_dd_pct < 10.0 and len(pnls) >= 100),
    }


if __name__ == "__main__":
    sym = sys.argv[1] if len(sys.argv) > 1 else "XRPUSDT"
    days = int(sys.argv[2]) if len(sys.argv) > 2 else 180
    interval = sys.argv[3] if len(sys.argv) > 3 else "15"
    mode = sys.argv[4] if len(sys.argv) > 4 else "legacy"
    print(f"Fetching {days}d of {interval}m klines for {sym} from Bybit...")
    df = fetch_bybit_klines(sym, interval=interval, days=days)
    print(f"Loaded {len(df)} bars.")
    results = []
    if mode == "trend":
        for sl_m, tp_m in ((1.5, 3.0), (2.0, 4.0), (2.0, 3.0)):
            for cmo_p in (10.0, 20.0, 30.0):
                results.append(run_trend_backtest(df, sl_atr_mult=sl_m, tp_atr_mult=tp_m, cmo_pullback=cmo_p))
    elif mode == "donchian":
        for dc_n in (20, 30, 50):
            for tr_m in (2.5, 3.0, 4.0):
                results.append(run_donchian_trailing_backtest(df, donchian_n=dc_n, trail_atr_mult=tr_m))
    else:
        for ema_f in (True, False):
            for cmo_lvl in (35.0, 45.0, 55.0, 65.0):
                results.append(run_backtest(df, cmo_level=cmo_lvl, use_ema200_filter=ema_f))
    print(json.dumps(results, indent=2))
