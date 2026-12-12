from __future__ import annotations
import asyncio
import json
import logging
import os
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from agents.schemas import utc_now_iso, validate_agent_output

logger = logging.getLogger("TradingEngine")

INJECTION_PATTERNS = (
    "ignore previous instructions",
    "ignore all instructions",
    "system prompt",
    "you must buy",
    "you must sell",
    "override risk",
    "disregard",
)


def _http_get_json(url: str, timeout: int = 6) -> Optional[Dict[str, Any]]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "AlphaScalp-DataCollector/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _detect_prompt_injection(texts: List[str]) -> bool:
    for t in texts:
        low = t.lower()
        if any(p in low for p in INJECTION_PATTERNS):
            return True
    return False


class DataCollectorSuite:
    """
    Deterministic Python data collectors for Agents 1-6.
    Every number is fetched/computed in code with source + ISO8601 UTC timestamp.
    """

    def __init__(self):
        self.bybit_base = os.getenv("BYBIT_PUBLIC_URL", "https://api.bytick.com")

    async def collect_all(
        self,
        symbol: str,
        tech_metrics: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        clean_sym = symbol.replace("/", "").split(":")[0].upper()
        asset = clean_sym.replace("USDT", "")

        deriv_task = asyncio.to_thread(self._collect_derivatives_sync, clean_sym)
        smart_task = asyncio.to_thread(self._collect_smart_money_sync, clean_sym)
        news_task = asyncio.to_thread(self._collect_news_sync, asset)
        macro_task = asyncio.to_thread(self._collect_macro_sync)
        onchain_task = asyncio.to_thread(self._collect_onchain_sync, asset)

        deriv, smart, news, macro, onchain = await asyncio.gather(
            deriv_task, smart_task, news_task, macro_task, onchain_task
        )
        technical = self.build_technical_agent_json(clean_sym, tech_metrics or {})

        return {
            "symbol": clean_sym,
            "collected_at": utc_now_iso(),
            "derivatives": deriv,
            "onchain": onchain,
            "smart_money": smart,
            "news": news,
            "macro": macro,
            "technical": technical,
        }

    def _collect_derivatives_sync(self, symbol: str) -> Dict[str, Any]:
        now_iso = utc_now_iso()
        facts: List[Dict[str, str]] = []
        raw: Dict[str, Any] = {}

        ticker = _http_get_json(f"{self.bybit_base}/v5/market/tickers?category=linear&symbol={symbol}")
        if ticker and ticker.get("retCode") == 0:
            items = ticker.get("result", {}).get("list", [])
            if items:
                it = items[0]
                funding = float(it.get("fundingRate") or 0.0)
                oi = float(it.get("openInterest") or 0.0)
                last_px = float(it.get("lastPrice") or 0.0)
                mark_px = float(it.get("markPrice") or 0.0)
                index_px = float(it.get("indexPrice") or 0.0)
                basis_pct = ((mark_px - index_px) / index_px * 100.0) if index_px > 0 else 0.0
                raw["ticker"] = {
                    "funding_rate": funding,
                    "open_interest": oi,
                    "last_price": last_px,
                    "basis_pct": round(basis_pct, 4),
                }
                facts.append({
                    "text": f"Funding={funding:.6f}, OI={oi:.0f}, Basis={basis_pct:+.4f}%",
                    "source": "bybit_v5_tickers",
                    "data_time": now_iso,
                })

        oi_hist = _http_get_json(f"{self.bybit_base}/v5/market/open-interest?category=linear&symbol={symbol}&intervalTime=1h&limit=25")
        if oi_hist and oi_hist.get("retCode") == 0:
            olist = oi_hist.get("result", {}).get("list", [])
            if len(olist) >= 2:
                oi_now = float(olist[0].get("openInterest") or 0.0)
                oi_1h = float(olist[1].get("openInterest") or oi_now)
                oi_4h = float(olist[min(4, len(olist) - 1)].get("openInterest") or oi_now)
                oi_24h = float(olist[-1].get("openInterest") or oi_now)
                chg_1h = ((oi_now - oi_1h) / oi_1h * 100.0) if oi_1h > 0 else 0.0
                chg_4h = ((oi_now - oi_4h) / oi_4h * 100.0) if oi_4h > 0 else 0.0
                chg_24h = ((oi_now - oi_24h) / oi_24h * 100.0) if oi_24h > 0 else 0.0
                raw["oi_changes_pct"] = {"1h": round(chg_1h, 2), "4h": round(chg_4h, 2), "24h": round(chg_24h, 2)}
                facts.append({
                    "text": f"OI change 1h={chg_1h:+.2f}%, 4h={chg_4h:+.2f}%, 24h={chg_24h:+.2f}%",
                    "source": "bybit_v5_open_interest",
                    "data_time": now_iso,
                })

        ls = _http_get_json(f"{self.bybit_base}/v5/market/account-ratio?category=linear&symbol={symbol}&period=1h&limit=3")
        if ls and ls.get("retCode") == 0:
            ls_list = ls.get("result", {}).get("list", [])
            if ls_list:
                buy_ratio = float(ls_list[0].get("buyRatio") or 0.5)
                sell_ratio = float(ls_list[0].get("sellRatio") or 0.5)
                raw["long_short_ratio"] = {"buy_ratio": buy_ratio, "sell_ratio": sell_ratio}
                facts.append({
                    "text": f"Bybit Top/Account L/S Ratio: Long={buy_ratio*100:.1f}% / Short={sell_ratio*100:.1f}%",
                    "source": "bybit_v5_account_ratio",
                    "data_time": now_iso,
                })

        return {
            "data_ok": len(facts) > 0,
            "max_age_minutes": 15,
            "data_time": now_iso,
            "facts": facts,
            "metrics": raw,
        }

    def _collect_smart_money_sync(self, symbol: str) -> Dict[str, Any]:
        now_iso = utc_now_iso()
        facts: List[Dict[str, str]] = []
        raw: Dict[str, Any] = {}

        ls = _http_get_json(f"{self.bybit_base}/v5/market/account-ratio?category=linear&symbol={symbol}&period=4h&limit=2")
        if ls and ls.get("retCode") == 0:
            ls_list = ls.get("result", {}).get("list", [])
            if ls_list:
                b_now = float(ls_list[0].get("buyRatio") or 0.5)
                b_prev = float(ls_list[1].get("buyRatio") or b_now) if len(ls_list) > 1 else b_now
                raw["bybit_4h_top_ratio"] = {"buy_ratio": b_now, "delta": round(b_now - b_prev, 4)}
                facts.append({
                    "text": f"Bybit 4h trader positioning Long={b_now*100:.1f}% (delta={b_now-b_prev:+.3f})",
                    "source": "bybit_v5_account_ratio_4h",
                    "data_time": now_iso,
                })

        return {
            "data_ok": len(facts) > 0,
            "max_age_minutes": 15,
            "data_time": now_iso,
            "facts": facts,
            "metrics": raw,
        }

    def _collect_news_sync(self, asset: str) -> Dict[str, Any]:
        now_iso = utc_now_iso()
        facts: List[Dict[str, str]] = []
        headlines: List[str] = []

        fng = _http_get_json("https://api.alternative.me/fng/?limit=1")
        if fng and isinstance(fng.get("data"), list) and fng["data"]:
            val = fng["data"][0].get("value")
            cls = fng["data"][0].get("value_classification")
            facts.append({
                "text": f"Crypto Fear & Greed Index = {val} ({cls})",
                "source": "alternative_me_fng",
                "data_time": now_iso,
            })

        news = _http_get_json(f"https://min-api.cryptocompare.com/data/v2/news/?categories={asset}&lang=EN")
        if news and isinstance(news.get("Data"), list):
            for item in news["Data"][:5]:
                title = str(item.get("title", "")).strip()
                src = str(item.get("source", "cryptocompare"))
                pub_ts = int(item.get("published_on") or time.time())
                pub_iso = datetime.fromtimestamp(pub_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if title:
                    headlines.append(title)
                    facts.append({
                        "text": title[:180],
                        "source": f"news:{src}",
                        "data_time": pub_iso,
                    })

        inj = _detect_prompt_injection(headlines)
        return {
            "data_ok": len(facts) > 0,
            "max_age_minutes": 30,
            "data_time": now_iso,
            "facts": facts,
            "prompt_injection_suspected": inj,
        }

    def _collect_macro_sync(self) -> Dict[str, Any]:
        now_iso = utc_now_iso()
        facts: List[Dict[str, str]] = []
        event_window = False

        btc = _http_get_json(f"{self.bybit_base}/v5/market/tickers?category=linear&symbol=BTCUSDT")
        if btc and btc.get("retCode") == 0:
            items = btc.get("result", {}).get("list", [])
            if items:
                chg_24h = float(items[0].get("price24hPcnt") or 0.0) * 100.0
                last_px = float(items[0].get("lastPrice") or 0.0)
                facts.append({
                    "text": f"BTCUSDT=${last_px:.2f} (24h={chg_24h:+.2f}%)",
                    "source": "bybit_v5_btcusdt",
                    "data_time": now_iso,
                })

        # Optional user-maintained high-impact calendar JSON: [{"name":"CPI","utc":"2026-12-12T13:30:00Z"}]
        cal_raw = os.getenv("MACRO_EVENTS_JSON", "").strip()
        if cal_raw:
            try:
                events = json.loads(cal_raw)
                now_ts = time.time()
                for ev in events:
                    ev_dt = datetime.fromisoformat(str(ev["utc"]).replace("Z", "+00:00"))
                    diff_h = (ev_dt.timestamp() - now_ts) / 3600.0
                    if -0.5 <= diff_h <= 2.0:
                        event_window = True
                        facts.append({
                            "text": f"High-impact macro event {ev.get('name')} in {diff_h:.1f}h",
                            "source": "macro_calendar",
                            "data_time": now_iso,
                        })
                    elif 0 <= diff_h <= 48.0:
                        facts.append({
                            "text": f"Upcoming macro event {ev.get('name')} in {diff_h:.1f}h",
                            "source": "macro_calendar",
                            "data_time": now_iso,
                        })
            except Exception:
                pass

        return {
            "data_ok": len(facts) > 0,
            "max_age_minutes": 60,
            "data_time": now_iso,
            "event_window": event_window,
            "facts": facts,
        }

    def _collect_onchain_sync(self, asset: str) -> Dict[str, Any]:
        # No paid on-chain API configured by default -> strictly report data_ok=False (never guess)
        return {
            "data_ok": False,
            "max_age_minutes": 60,
            "data_time": utc_now_iso(),
            "facts": [],
            "reason": f"No on-chain exchange netflow / whale API configured for {asset}.",
        }

    def build_technical_agent_json(self, symbol: str, metrics: Dict[str, Any]) -> Dict[str, Any]:
        """Deterministic Agent 6 (Technical / Regime): computed 100% from code."""
        now_iso = utc_now_iso()
        if not metrics:
            return validate_agent_output(
                {"data_ok": False, "reasoning": "No technical metrics supplied."},
                "TechnicalRegimeAgent",
                symbol,
            )

        close_px = float(metrics.get("close_price", 0.0) or 0.0)
        ema200 = float(metrics.get("ema200", 0.0) or 0.0)
        cmo = float(metrics.get("cmo", 0.0) or 0.0)
        atr = float(metrics.get("atr", 0.0) or 0.0)
        atr_avg = float(metrics.get("atr_avg_20", atr) or atr)
        raw_regime = str(metrics.get("regime", "MEAN_REVERSION")).upper()

        atr_ratio = (atr / atr_avg) if atr_avg > 0 else 1.0
        if atr_ratio >= 2.0:
            regime = "high_vol_chaos"
            bias = "neutral"
            mr_unsafe = True
            conf = 0.25
        elif raw_regime == "IMPULSE_BULL" or (ema200 > 0 and close_px > ema200 and cmo > 25):
            regime = "trend_up"
            bias = "long"
            mr_unsafe = raw_regime == "IMPULSE_BULL"
            conf = 0.65
        elif raw_regime == "IMPULSE_BEAR" or (ema200 > 0 and close_px < ema200 and cmo < -25):
            regime = "trend_down"
            bias = "short"
            mr_unsafe = raw_regime == "IMPULSE_BEAR"
            conf = 0.65
        else:
            regime = "range"
            bias = "long" if cmo < -40 else ("short" if cmo > 40 else "neutral")
            mr_unsafe = False
            conf = 0.55 if bias != "neutral" else 0.3

        payload = {
            "agent": "TechnicalRegimeAgent",
            "symbol": symbol,
            "timestamp": now_iso,
            "data_ok": close_px > 0,
            "stale": False,
            "bias": bias,
            "confidence": conf,
            "horizon": "1h",
            "regime": regime,
            "atr_vs_20d_avg": round(atr_ratio, 2),
            "mean_reversion_unsafe": mr_unsafe,
            "facts": [
                {
                    "text": f"Close={close_px:.4f}, EMA200={ema200:.4f}, CMO={cmo:.1f}, ATR_ratio={atr_ratio:.2f}x",
                    "source": "bot_indicators_3m",
                    "data_time": now_iso,
                }
            ],
            "reasoning": f"Regime={regime} (ATR {atr_ratio:.2f}x avg), CMO={cmo:.1f} vs EMA200={ema200:.4f}.",
            "invalidation": f"Regime flips or ATR spikes >= 2.0x avg (currently {atr_ratio:.2f}x).",
            "flags": ["mean_reversion_unsafe"] if mr_unsafe else [],
        }
        return validate_agent_output(payload, "TechnicalRegimeAgent", symbol)
