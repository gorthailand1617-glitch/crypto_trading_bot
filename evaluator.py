from __future__ import annotations
import json
import sqlite3
import sys
from typing import Any, Dict, List


def _profit_factor(returns: List[float]) -> float:
    gains = sum(r for r in returns if r > 0)
    losses = abs(sum(r for r in returns if r < 0))
    if losses == 0:
        return round(gains, 4) if gains > 0 else 0.0
    return round(gains / losses, 3)


def _max_drawdown_pct(returns: List[float]) -> float:
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in returns:
        equity *= (1.0 + r)
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak
        if dd > max_dd:
            max_dd = dd
    return round(max_dd * 100.0, 2)


def evaluate_agents(db_path: str = "trades.db") -> Dict[str, Any]:
    """
    Weekly Evaluator (Agent 9):
    Computes per-agent hit_rate, average 1h/4h/24h returns, ablation Profit Factor/Drawdown,
    split by market regime (trend vs range). Enforces sample_size >= 30 before any recommendation.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='agent_signals'")
    if not cur.fetchone():
        conn.close()
        return {"status": "no_data", "message": "agent_signals table not initialized yet."}

    rows = [dict(r) for r in cur.execute("SELECT * FROM agent_signals ORDER BY timestamp ASC").fetchall()]
    conn.close()

    if not rows:
        return {"status": "no_data", "total_signals": 0, "agents": {}}

    agent_names = ["derivatives", "onchain", "smart_money", "news", "macro", "technical"]
    report: Dict[str, Any] = {"status": "ok", "total_signals": len(rows), "agents": {}}

    baseline_rets_4h: List[float] = []
    for row in rows:
        ep = float(row.get("entry_price") or 0.0)
        p4 = row.get("price_4h")
        if ep > 0 and p4 is not None:
            side = str(row.get("strategy_side", "BUY")).upper()
            ret = ((float(p4) - ep) / ep) if side == "BUY" else ((ep - float(p4)) / ep)
            baseline_rets_4h.append(ret)

    report["baseline_4h"] = {
        "samples": len(baseline_rets_4h),
        "profit_factor": _profit_factor(baseline_rets_4h),
        "max_drawdown_pct": _max_drawdown_pct(baseline_rets_4h),
    }

    for name in agent_names:
        hits_1h: List[int] = []
        hits_4h: List[int] = []
        hits_24h: List[int] = []
        ablation_rets_4h: List[float] = []
        by_regime: Dict[str, List[int]] = {"trend": [], "range": []}

        for row in rows:
            ep = float(row.get("entry_price") or 0.0)
            if ep <= 0:
                continue
            try:
                agents_data = json.loads(row.get("agents_json") or "{}")
            except Exception:
                continue
            ag = agents_data.get(name, {})
            if not ag.get("data_ok") or ag.get("stale"):
                continue
            bias = str(ag.get("bias", "neutral")).lower()
            if bias not in {"long", "short"}:
                continue

            regime_bucket = "trend" if "trend" in str(row.get("regime", "")).lower() else "range"
            for col, bucket in (("price_1h", hits_1h), ("price_4h", hits_4h), ("price_24h", hits_24h)):
                px = row.get(col)
                if px is not None:
                    ret = (float(px) - ep) / ep
                    dir_ret = ret if bias == "long" else -ret
                    hit = 1 if dir_ret > 0 else 0
                    bucket.append(hit)
                    if col == "price_4h":
                        ablation_rets_4h.append(dir_ret)
                        by_regime[regime_bucket].append(hit)

        n = len(hits_4h)
        if n < 30:
            report["agents"][name] = {
                "status": "insufficient_sample",
                "sample_size_4h": n,
                "proposed_weight": None,
                "requires_human_approval": True,
            }
            continue

        hr_1h = round(sum(hits_1h) / max(1, len(hits_1h)), 3)
        hr_4h = round(sum(hits_4h) / n, 3)
        hr_24h = round(sum(hits_24h) / max(1, len(hits_24h)), 3)
        pf_with = _profit_factor(ablation_rets_4h)
        dd_with = _max_drawdown_pct(ablation_rets_4h)
        proposed_weight = 0.0 if hr_4h <= 0.52 else round(min(1.0, (hr_4h - 0.5) * 4.0), 2)

        report["agents"][name] = {
            "status": "evaluated",
            "sample_size_4h": n,
            "hit_rate_1h": hr_1h,
            "hit_rate_4h": hr_4h,
            "hit_rate_24h": hr_24h,
            "ablation_4h": {
                "profit_factor": pf_with,
                "max_drawdown_pct": dd_with,
            },
            "regime_hit_rate_4h": {
                k: round(sum(v) / len(v), 3) if v else None for k, v in by_regime.items()
            },
            "proposed_weight": proposed_weight,
            "requires_human_approval": True,
        }

    return report


if __name__ == "__main__":
    db = sys.argv[1] if len(sys.argv) > 1 else "trades.db"
    print(json.dumps(evaluate_agents(db), indent=2, ensure_ascii=False))
