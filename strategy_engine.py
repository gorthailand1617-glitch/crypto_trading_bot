from __future__ import annotations
from typing import Any, Dict


def evaluate_entry_signal(
    close_price: float,
    vwap_val: float,
    vwap_upper_val: float,
    vwap_lower_val: float,
    ema200_val: float,
    cmo_val: float,
    atr_val: float,
    regime: str,
    cmo_upper: float = 60.0,
    cmo_lower: float = -65.0,
    use_ema200_filter: bool = True,
) -> Dict[str, Any]:
    """
    Pure, deterministic strategy signal evaluator shared by bot.py and backtest.py.
    Returns dict with decision_action, entry_side, stop_loss, target1, and blocked_reason.
    """
    decision_action = None
    entry_side = None
    stop_loss = 0.0
    target1 = 0.0
    blocked_reason = ""

    if "IMPULSE" in regime:
        if regime == "IMPULSE_BULL":
            decision_action = "BUY_BREAKOUT"
            entry_side = "BUY"
            stop_loss = close_price - (2.5 * atr_val)
            target1 = close_price + (3.0 * atr_val)
        elif regime == "IMPULSE_BEAR":
            decision_action = "SELL_BREAKOUT"
            entry_side = "SELL"
            stop_loss = close_price + (2.5 * atr_val)
            target1 = close_price - (3.0 * atr_val)
    elif regime == "MEAN_REVERSION":
        if close_price <= vwap_lower_val and cmo_val < cmo_lower:
            if not use_ema200_filter or close_price > ema200_val:
                decision_action = "BUY_REVERSION"
                entry_side = "BUY"
                stop_loss = close_price - (2.5 * atr_val)
                target1 = vwap_val
            else:
                blocked_reason = (
                    f"🚫 [EMA 200 TREND FILTER] Blocked Long MEAN_REVERSION: "
                    f"Close price ({close_price:.4f}) < EMA 200 ({ema200_val:.4f})"
                )
        elif close_price >= vwap_upper_val and cmo_val > cmo_upper:
            if not use_ema200_filter or close_price < ema200_val:
                decision_action = "SELL_REVERSION"
                entry_side = "SELL"
                stop_loss = close_price + (2.5 * atr_val)
                target1 = vwap_val
            else:
                blocked_reason = (
                    f"🚫 [EMA 200 TREND FILTER] Blocked Short MEAN_REVERSION: "
                    f"Close price ({close_price:.4f}) > EMA 200 ({ema200_val:.4f}) [Market is Bullish, no counter-trend Short]"
                )

    return {
        "decision_action": decision_action,
        "entry_side": entry_side,
        "stop_loss": stop_loss,
        "target1": target1,
        "blocked_reason": blocked_reason,
    }
