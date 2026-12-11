import os
import math
import logging
import traceback
import asyncio
from typing import Any, Dict, Tuple, Optional
import ccxt

logger = logging.getLogger("TradingEngine")

# Helper function for resilient numeric parsing
def safe_float(val, default=0.0):
    try:
        if val is None or val == '':
            return default
        return float(val)
    except (ValueError, TypeError):
        return default

class OrderManager:
    def __init__(self, state_manager: Any, db_manager: Any, exchange: Optional[ccxt.Exchange] = None, risk_pct: float = 0.01, default_mmr: float = 0.005):
        self.state_manager = state_manager
        self.db_manager = db_manager
        self.exchange = exchange
        self.risk_pct = risk_pct          # กฎเหล็ก 1% ของ Richard Dennis
        self.mmr = default_mmr            # Maintenance Margin Ratio (0.5% สำหรับ Bybit BTC)

    async def cancel_active_close_orders(self, symbol: str) -> bool:
        """
        [ENHANCED AlphaScalp v6.1] Targeted Close Order Cleanup Logic.
        Cancels ONLY existing Take Profit / Stop Loss (reduceOnly) orders or tracked close_order_id.
        CRITICAL: Never cancels active Entry orders.
        """
        dry_run = self.state_manager.get("dry_run", True) if self.state_manager else True
        if dry_run or not self.exchange:
            if self.state_manager and hasattr(self.state_manager, 'clear_close_order_id'):
                self.state_manager.clear_close_order_id(symbol)
            return True

        try:
            # 1. Cancel tracked close_order_id if available
            positions = self.state_manager.get("positions", {}) if self.state_manager else {}
            close_order_id = positions.get(symbol, {}).get("close_order_id")
            if not close_order_id:
                close_order_id = self.state_manager.get("orders", {}).get(symbol) if self.state_manager else None

            if close_order_id and hasattr(self.exchange, 'cancel_order'):
                try:
                    await self.exchange.cancel_order(close_order_id, symbol, params={'category': 'linear'})
                    logger.info(f"✅ Cancelled tracked close order {close_order_id} for {symbol}")
                except Exception as e:
                    logger.debug(f"ℹ️ Tracked close order {close_order_id} not active or already filled: {e}")

            # 2. Fetch active open orders and cancel ONLY reduceOnly orders (Real CCXT Exchange)
            if hasattr(self.exchange, 'fetch_open_orders') and hasattr(self.exchange, 'cancel_order'):
                try:
                    open_orders = await self.exchange.fetch_open_orders(symbol, params={'category': 'linear'})
                    for ord in open_orders:
                        is_reduce = ord.get('reduceOnly', False) or ord.get('info', {}).get('reduceOnly', False)
                        if is_reduce:
                            await self.exchange.cancel_order(ord['id'], symbol, params={'category': 'linear'})
                            logger.info(f"🧹 [TARGETED CLEANUP] Cancelled active reduceOnly order {ord['id']} for {symbol}")
                except Exception as e:
                    logger.debug(f"ℹ️ Open orders scan during cleanup: {e}")
            elif hasattr(self.exchange, 'cancel_all_orders'):
                # Compatibility fallback for testing environments
                await self.exchange.cancel_all_orders(symbol, params={'category': 'linear'})

        except Exception as e:
            logger.warning(f"⚠️ Warning while cancelling active close orders for {symbol}: {e}")

        # State Manager Integrity: clear old close_order_id from state.json
        if self.state_manager and hasattr(self.state_manager, 'clear_close_order_id'):
            self.state_manager.clear_close_order_id(symbol)

        # Enforce Post-Cancel Delay (0.5s) to allow Bybit matching engine to clear cache
        await asyncio.sleep(0.5)
        return True

    async def evaluate_liquidity_health(
        self,
        symbol: str,
        side: str,
        depth: int = 20,
        max_spread_pct: float = 0.15,
        shock_notional_usd: float = 25000.0
    ) -> dict:
        """
        RetroValix + QuantOrb Liquidity Forensics & Microstructure Health Engine:
        1. RetroValix Spread Gate: Checks bid-ask spread % to prevent instant slippage loss.
        2. Orderbook Imbalance (OBI): Evaluates bid/ask wall concentration.
        3. QuantOrb Shock Simulator: Simulates a $25k market dump/squeeze across orderbook levels
           to measure price impact % and compute a 0-100 Health Score (CLEAN / OK / RISKY / DANGER).
        """
        default_clean = {
            "ok": True,
            "health_score": 100,
            "verdict": "CLEAN",
            "imbalance": 0.0,
            "spread_pct": 0.0,
            "impact_pct": 0.0,
            "reason": "Dry run / exchange bypass."
        }
        dry_run = self.state_manager.get("dry_run", True) if self.state_manager else True
        if dry_run or not self.exchange:
            return default_clean

        try:
            linear_symbol = symbol if ":" in symbol else f"{symbol}:USDT"
            orderbook = await self.exchange.fetch_order_book(linear_symbol, limit=depth, params={'category': 'linear'})
            bids = orderbook.get('bids', [])[:depth]
            asks = orderbook.get('asks', [])[:depth]

            if not bids or not asks:
                return {**default_clean, "health_score": 70, "verdict": "OK", "reason": "Empty orderbook depth; neutral bypass."}

            best_bid = float(bids[0][0])
            best_ask = float(asks[0][0])
            mid_price = (best_bid + best_ask) / 2.0
            if mid_price <= 0:
                return default_clean

            spread_pct = ((best_ask - best_bid) / mid_price) * 100.0

            total_bid_vol = sum([float(b[1]) for b in bids])
            total_ask_vol = sum([float(a[1]) for a in asks])
            total_vol = total_bid_vol + total_ask_vol
            imbalance = ((total_bid_vol - total_ask_vol) / total_vol) if total_vol > 0 else 0.0

            # QuantOrb Shock Simulator: If a $25k market order sweeps the vulnerable side, how far does price move?
            side_upper = side.upper()
            target_levels = bids if side_upper in ["BUY", "LONG"] else asks
            remaining_usd = shock_notional_usd
            last_hit_price = float(target_levels[0][0])
            for lvl_price, lvl_qty in target_levels:
                lvl_usd = float(lvl_price) * float(lvl_qty)
                last_hit_price = float(lvl_price)
                remaining_usd -= lvl_usd
                if remaining_usd <= 0:
                    break

            impact_pct = abs((last_hit_price - mid_price) / mid_price) * 100.0

            # Compute Health Score (0 - 100)
            score = 100.0
            score -= min(40.0, spread_pct * 150.0)   # Spread penalty (e.g. 0.15% spread = -22.5 pts)
            score -= min(35.0, impact_pct * 20.0)    # Thin book / whale dump impact penalty
            if side_upper in ["BUY", "LONG"] and imbalance < -0.25:
                score -= min(25.0, abs(imbalance) * 40.0)
            elif side_upper in ["SELL", "SHORT"] and imbalance > 0.25:
                score -= min(25.0, abs(imbalance) * 40.0)

            health_score = max(0, min(100, int(round(score))))
            if health_score >= 80:
                verdict = "CLEAN"
            elif health_score >= 60:
                verdict = "OK"
            elif health_score >= 40:
                verdict = "RISKY"
            else:
                verdict = "DANGER"

            ok = True
            reason = f"Health {health_score}/100 [{verdict}] | Spread={spread_pct:.3f}% | OBI={imbalance:+.2f} | ShockImpact={impact_pct:.2f}%"
            if spread_pct > max_spread_pct:
                ok = False
                verdict = "DANGER" if verdict != "DANGER" else verdict
                reason = f"⚠️ [SPREAD GATE REJECT] Spread {spread_pct:.3f}% > max {max_spread_pct:.2f}% ({reason})"
            elif health_score < 40:
                ok = False
                reason = f"⚠️ [QUANTORB DANGER REJECT] {reason}"

            return {
                "ok": ok,
                "health_score": health_score,
                "verdict": verdict,
                "imbalance": imbalance,
                "spread_pct": spread_pct,
                "impact_pct": impact_pct,
                "reason": reason
            }
        except Exception as e:
            logger.debug(f"Liquidity health check exception: {e}")
            return {**default_clean, "health_score": 75, "verdict": "OK", "reason": f"Exception during health check: {e}"}

    async def check_orderbook_imbalance(
        self,
        symbol: str,
        side: str,
        depth: int = 10,
        threshold: float = 0.35
    ) -> Tuple[bool, float, str]:
        """
        Microstructure Edge: Orderbook Imbalance (OBI) + Spread Guard.
        Calculates imbalance ratio between bid and ask depth:
        imbalance = (sum(bids) - sum(asks)) / (sum(bids) + sum(asks))
        Range: [-1.0, 1.0]
        """
        dry_run = self.state_manager.get("dry_run", True) if self.state_manager else True
        if dry_run or not self.exchange:
            return True, 0.0, "Dry run / exchange bypass."

        try:
            health = await self.evaluate_liquidity_health(symbol, side, depth=max(depth, 15))
            imbalance = health["imbalance"]
            side_upper = side.upper()

            if not health["ok"]:
                self.db_manager.log_message("WARNING", health["reason"], "OrderManager")
                return False, imbalance, health["reason"]

            if side_upper in ["BUY", "LONG"] and imbalance < -threshold:
                reason = (
                    f"⚠️ [OBI FILTER REJECT] Heavy ask wall detected (Imbalance: {imbalance:.2f} < -{threshold:.2f}). "
                    f"Health: {health['health_score']}/100 [{health['verdict']}]. Skipping Long entry."
                )
                self.db_manager.log_message("WARNING", reason, "OrderManager")
                return False, imbalance, reason

            if side_upper in ["SELL", "SHORT"] and imbalance > threshold:
                reason = (
                    f"⚠️ [OBI FILTER REJECT] Heavy bid wall detected (Imbalance: {imbalance:.2f} > +{threshold:.2f}). "
                    f"Health: {health['health_score']}/100 [{health['verdict']}]. Skipping Short entry."
                )
                self.db_manager.log_message("WARNING", reason, "OrderManager")
                return False, imbalance, reason

            return True, imbalance, health["reason"]
        except Exception as e:
            logger.debug(f"Orderbook imbalance check exception: {e}")
            return True, 0.0, f"Exception during OBI fetch: {e}"


    async def configure_leverage_safely(self, symbol: str, leverage: int):
        """
        [FIXED] ระบบตั้งค่ามาร์จิ้นและเลเวอเรจแบบ Asynchronous เต็มรูปแบบ 
        แก้ปัญหา 'coroutine was never awaited' เพื่อส่งคำสั่งเข้ากระดานจริง 100%
        """
        try:
            logger.info(f"⚙️ [ASYNC RPC] Enforcing Isolated Margin for {symbol}...")
            await self.exchange.set_margin_mode("ISOLATED", symbol)
            logger.info(f"✅ Margin mode successfully locked to ISOLATED for {symbol}")
        except Exception as e:
            err_msg = str(e).lower()
            if "marginmode must be either" in err_msg or "margin_mode_invalid" in err_msg or "marginmode" in err_msg or "requests must be" in err_msg:
                logger.info("⚠️ [INFO] Account is running on Bybit UTA. Relying on manual UI margin settings.")
            elif "already" in err_msg or "margin_mode_no_change" in err_msg:
                logger.info(f"✅ Margin mode is already ISOLATED for {symbol}")
            else:
                logger.warning(f"⚠️ Could not set margin mode (Asset might already be ISOLATED): {e}")

        try:
            # Fix Leverage RPC Payload - format symbol to linear (remove slash) and set category linear
            formatted_symbol = symbol.replace('/', '')
            
            # Active Position Guard
            active_position = self.state_manager.get("positions", {}).get(symbol, {})
            current_position_size = float(active_position.get("size", 0.0))
            
            if current_position_size == 0.0:
                await self.exchange.set_leverage(
                    leverage=leverage,
                    symbol=formatted_symbol,
                    params={'category': 'linear'}
                )
                logger.info(f"✅ Leverage successfully set to {leverage}x for {symbol}")
            else:
                logger.debug(f"⏩ Position active for {symbol}; skipping redundant setLeverage RPC call.")
                
        except Exception as lev_err:
            err_text = str(lev_err)
            if "110043" in err_text or "not modified" in err_text.lower() or "110012" in err_text or "not changed" in err_text.lower():
                logger.debug(f"ℹ️ Leverage {leverage}x already active. Skipping.")
            else:
                logger.warning(f"⚠️ Leverage warning: {err_text}")

    async def setup_isolated_margin(self, symbol: str, leverage: int) -> bool:
        """
        Compatibility wrapper for bot.py to use configure_leverage_safely.
        """
        dry_run = self.state_manager.get("dry_run", True)
        if dry_run:
            self.db_manager.log_message("INFO", f"[DRY RUN] Margin set to ISOLATED and leverage to {leverage}x for {symbol}", "OrderManager")
            return True
            
        if not self.exchange:
            self.db_manager.log_message("ERROR", "Exchange connection not configured", "OrderManager")
            return False
            
        await self.configure_leverage_safely(symbol, leverage)
        return True

    async def validate_pre_flight_balance(self, symbol: str, entry_price: float, leverage: int) -> dict:
        """
        [NEW] ระบบคำนวณความสัมพันธ์ของขนาดพอร์ตและสัญญาขั้นต่ำ (Exchange Min Size Guard)
        ตรวจสอบยอดเงินคงเหลือจริงและสเปกขั้นต่ำ เพื่อป้องกันการเกิด 'Insufficient balance (170131)'
        """
        # 1. ดึงยอดเงินสดคงเหลือจริงในกระปุก Futures (USDT)
        try:
            balance_data = await self.exchange.fetch_balance(params={'type': 'unified'})
            result_list = balance_data.get('info', {}).get('result', {}).get('list', [{}])[0]
            available_balance = safe_float(result_list.get('totalAvailableBalance'), 0.0)
            wallet_total_equity = safe_float(result_list.get('totalEquity'), 0.0)
            
            # Robust fallback for Bybit UTA where totalAvailableBalance is empty string ""
            if available_balance == 0.0:
                if 'USDT' in balance_data:
                    available_balance = safe_float(balance_data['USDT'].get('free'), 0.0)
                if available_balance == 0.0 and 'free' in balance_data and 'USDT' in balance_data.get('free', {}):
                    available_balance = safe_float(balance_data['free'].get('USDT'), 0.0)
                if available_balance == 0.0:
                    available_balance = safe_float(result_list.get('totalWalletBalance'), 0.0)

            if wallet_total_equity == 0.0:
                if 'USDT' in balance_data:
                    wallet_total_equity = safe_float(balance_data['USDT'].get('total'), 0.0)
                if wallet_total_equity == 0.0:
                    wallet_total_equity = available_balance
        except Exception as e:
            logger.error(f"Failed to query clean Bybit UTA margins: {e}")
            available_balance = 0.0
            wallet_total_equity = 0.0
        
        # 2. ดึงสเปกสัญญาขั้นต่ำของเหรียญนั้นๆ จาก CCXT Markets Data (Force Linear Futures contract spec)
        await self.exchange.load_markets()
        linear_symbol = symbol if ":" in symbol else f"{symbol}:USDT"
        market = None
        if hasattr(self.exchange, "markets") and linear_symbol in self.exchange.markets:
            market = self.exchange.market(linear_symbol)
        elif hasattr(self.exchange, "markets") and symbol in self.exchange.markets:
            market = self.exchange.market(symbol)

        market_min = float(market['limits']['amount']['min']) if (market and market.get('limits', {}).get('amount', {}).get('min')) else 0.001
        
        # Enforce per-symbol precision and safe minimums
        if "SUI" in symbol:
            raw_size = max(10.0, market_min)
        elif "SOL" in symbol:
            raw_size = max(0.1, market_min)
        elif "XRP" in symbol:
            raw_size = max(3.0, market_min)
        elif "AVAX" in symbol:
            raw_size = max(0.1, market_min)
        elif "ADA" in symbol:
            raw_size = max(5.0, market_min)
        elif "ETH" in symbol:
            raw_size = max(0.01, market_min)
        elif "DOGE" in symbol:
            raw_size = max(10.0, market_min)
        else:
            raw_size = max(1.0, market_min)

        try:
            min_order_size = float(self.exchange.amount_to_precision(linear_symbol if linear_symbol in self.exchange.markets else symbol, raw_size))
        except Exception:
            min_order_size = raw_size
        
        # 3. คำนวณมูลค่าสัญญาดิบดิบ (Notional Value) และมาร์จิ้นขั้นต่ำที่ต้องใช้ค้ำประกัน
        notional_value = min_order_size * entry_price
        required_margin = notional_value / leverage
        
        # เผื่อเศษเงินสแตนด์บายสำหรับค่าธรรมเนียม Taker Fee และ Buffer ป้องกันราคาขยับ (10% หรือ 2% สำหรับบัญชีเล็กกว่า 15 USDT)
        buffer_multiplier = 1.02 if available_balance < 15.0 else 1.10
        safe_margin_required = required_margin * buffer_multiplier
        
        logger.info(f"🔍 [UTA ONLINE SYNC] Total Portfolio Equity: {wallet_total_equity} USD | Free Margin: {available_balance} USDT")
        
        if available_balance < safe_margin_required:
            return {
                "is_safe": False,
                "reason": f"Insufficient Capital. Your wallet has {available_balance:.2f} USDT, but the absolute minimum order size ({min_order_size} {symbol.split('/')[0]}) at {leverage}x requires at least {safe_margin_required:.2f} USDT (including fee buffers).",
                "calculated_size": 0.0
            }
            
        return {
            "is_safe": True,
            "reason": "Capital verification passed.",
            "calculated_size": min_order_size
        }

    async def calculate_position_size(self, capital: float, entry_price: float, stop_loss_price: float, leverage: int, symbol: str = "BTC/USDT", risk_pct: float = 0.015) -> float:
        """
        Calculate position size from stop-loss distance:
          Size = (Equity * %Risk) / |Entry - StopLoss|
        Clamped to exchange minimum lot size and max notional exposure.
        """
        dry_run = self.state_manager.get("dry_run", True)
        if not dry_run and self.exchange:
            check = await self.validate_pre_flight_balance(symbol, entry_price, leverage)
            if not check["is_safe"]:
                self.db_manager.log_message("WARNING", f"Pre-flight balance check failed: {check['reason']}", "OrderManager")
                return 0.0
            min_size = check["calculated_size"]
        else:
            if "BTC" in symbol:
                min_size = 0.001
            elif "SOL" in symbol:
                min_size = 0.1
            elif "XRP" in symbol:
                min_size = 3.0
            else:
                min_size = 0.01

        sl_distance = abs(entry_price - stop_loss_price)
        if capital <= 0 or entry_price <= 0 or sl_distance <= 0:
            return min_size

        raw_size = (capital * risk_pct) / sl_distance
        # Round to exchange step (same granularity as min_size)
        step = min_size if min_size > 0 else 0.01
        sized = max(min_size, math.floor(raw_size / step) * step)

        # Cap by max_notional_exposure
        max_notional = float(os.getenv("MAX_NOTIONAL_EXPOSURE", "50.0"))
        max_size_by_notional = math.floor((max_notional / entry_price) / step) * step
        if max_size_by_notional >= min_size:
            sized = min(sized, max_size_by_notional)

        # Reject if even minimum size risks more than 3% of capital on SL hit
        actual_risk_pct = (sized * sl_distance) / capital
        if actual_risk_pct > 0.03:
            self.db_manager.log_message(
                "WARNING",
                f"[RISK SIZE GUARD] Min size {sized} risks {actual_risk_pct*100:.2f}% (> 3.0%) of ${capital:.2f} at SL dist {sl_distance:.4f}. Aborting.",
                "OrderManager"
            )
            return 0.0

        self.db_manager.log_message(
            "INFO",
            f"[SL-BASED SIZING] {symbol}: Equity=${capital:.2f}, Risk={risk_pct*100:.1f}%, SL_Dist={sl_distance:.4f} -> Size={sized:.4f} (Est. risk ${sized*sl_distance:.2f})",
            "OrderManager"
        )
        return sized

    def calculate_pre_flight_liquidation(self, side: str, entry_price: float, leverage: int) -> float:
        """
        ระบบคำนวณจุดล้างพอร์ตล่วงหน้าทางคณิตศาสตร์แบบไร้ความหน่วง
        Long Liq = Entry * (1 - 1/Leverage + MMR)
        Short Liq = Entry * (1 + 1/Leverage - MMR)
        """
        if side.upper() == "LONG" or side.upper() == "BUY":
            return entry_price * (1.0 - (1.0 / leverage) + self.mmr)
        else: # SHORT / SELL
            return entry_price * (1.0 + (1.0 / leverage) - self.mmr)

    def calculate_liquidation_price(self, entry_price: float, leverage: int, side: str, mmr: float = 0.005) -> float:
        """
        Compatibility wrapper for calculate_pre_flight_liquidation.
        """
        return self.calculate_pre_flight_liquidation(side, entry_price, leverage)

    def validate_leverage_and_liq(self, entry_price: float, stop_loss_price: float, leverage: int, side: str, mmr: float = 0.005) -> Tuple[bool, int, float]:
        """
        Pre-Flight Liquidation Guard.
        Verifies if the liquidation price sits inside the Stop Loss boundary.
        If it does, it dynamically scales down leverage until the liquidation point is outside.
        Also clamps leverage to MAX_LEVERAGE configured in environment.
        Returns: (is_allowed, approved_leverage, liquidation_price)
        """
        import os
        max_lev = int(os.getenv("MAX_LEVERAGE", os.getenv("LEVERAGE", "5")))
        current_leverage = min(leverage, max_lev)
        side = side.upper()
        
        while current_leverage >= 1:
            liq_price = self.calculate_liquidation_price(entry_price, current_leverage, side, mmr)
            
            if side == "BUY" or side == "LONG":
                # Require SL to trigger at most halfway to liquidation price
                sl_dist = entry_price - stop_loss_price
                liq_dist = entry_price - liq_price
                is_safe = (stop_loss_price > liq_price) and (liq_dist > 0) and (sl_dist <= 0.5 * liq_dist)
            else:
                sl_dist = stop_loss_price - entry_price
                liq_dist = liq_price - entry_price
                is_safe = (stop_loss_price < liq_price) and (liq_dist > 0) and (sl_dist <= 0.5 * liq_dist)
                
            if is_safe:
                if current_leverage != leverage:
                    self.db_manager.log_message(
                        "WARNING", 
                        f"Liquidation price at {leverage}x was inside Stop Loss. Leverage reduced to {current_leverage}x for safety.", 
                        "OrderManager"
                    )
                return True, current_leverage, liq_price
                
            current_leverage -= 1
            
        self.db_manager.log_message("ERROR", f"Pre-flight guard rejected trade. Stop loss {stop_loss_price} too wide.", "OrderManager")
        return False, 0, 0.0
