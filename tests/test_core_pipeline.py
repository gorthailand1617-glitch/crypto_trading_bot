import os
import tempfile
import unittest

from strategy_engine import evaluate_donchian_signal, evaluate_entry_signal, parse_timeframe_minutes
from risk_manager import RiskManager
from agents.schemas import validate_agent_output, validate_synthesizer_output
from agents.data_collectors import DataCollectorSuite
from utils.db_manager import DBManager
from evaluator import evaluate_agents


class TestCorePipeline(unittest.TestCase):
    def test_donchian_and_timeframe_parser(self):
        self.assertEqual(parse_timeframe_minutes("4h"), 240)
        self.assertEqual(parse_timeframe_minutes("15m"), 15)
        long_sig = evaluate_donchian_signal(1.05, dc_high_val=1.02, dc_low_val=0.95, ema200_val=0.98, atr_val=0.01, trail_atr_mult=3.0)
        self.assertEqual(long_sig["entry_side"], "BUY")
        self.assertAlmostEqual(long_sig["stop_loss"], 1.02, places=4)
        blocked = evaluate_donchian_signal(1.05, dc_high_val=1.02, dc_low_val=0.95, ema200_val=1.10, atr_val=0.01)
        self.assertIsNone(blocked["entry_side"])

    def test_strategy_ema200_blocks_and_allows(self):
        blocked = evaluate_entry_signal(
            close_price=0.777, vwap_val=0.785, vwap_upper_val=0.79, vwap_lower_val=0.78,
            ema200_val=0.785, cmo_val=-70.0, atr_val=0.002, regime="MEAN_REVERSION",
            cmo_upper=60.0, cmo_lower=-65.0, use_ema200_filter=True,
        )
        self.assertIsNone(blocked["entry_side"])
        self.assertIn("EMA 200", blocked["blocked_reason"])

        allowed = evaluate_entry_signal(
            close_price=0.777, vwap_val=0.785, vwap_upper_val=0.79, vwap_lower_val=0.78,
            ema200_val=0.785, cmo_val=-70.0, atr_val=0.002, regime="MEAN_REVERSION",
            cmo_upper=60.0, cmo_lower=-65.0, use_ema200_filter=False,
        )
        self.assertEqual(allowed["entry_side"], "BUY")
        self.assertEqual(allowed["decision_action"], "BUY_REVERSION")

    def test_impulse_breakout_target1_direction(self):
        bull = evaluate_entry_signal(
            close_price=1.0, vwap_val=0.98, vwap_upper_val=0.99, vwap_lower_val=0.97,
            ema200_val=0.95, cmo_val=50.0, atr_val=0.01, regime="IMPULSE_BULL",
        )
        self.assertGreater(bull["target1"], 1.0)
        self.assertLess(bull["stop_loss"], 1.0)

        bear = evaluate_entry_signal(
            close_price=1.0, vwap_val=1.02, vwap_upper_val=1.03, vwap_lower_val=1.01,
            ema200_val=1.05, cmo_val=-50.0, atr_val=0.01, regime="IMPULSE_BEAR",
        )
        self.assertLess(bear["target1"], 1.0)
        self.assertGreater(bear["stop_loss"], 1.0)

    def test_correlated_risk_cap(self):
        rm = RiskManager()
        ok, _ = rm.validate_correlated_exposure("XRP/USDT", [{"symbol": "SOL/USDT", "contracts": 0.1}])
        self.assertFalse(ok)
        ok_same, _ = rm.validate_correlated_exposure("XRP/USDT", [{"symbol": "XRP/USDT", "contracts": 3.0}])
        self.assertTrue(ok_same)

    def test_agent_and_synthesizer_schemas(self):
        ag = validate_agent_output({"bias": "long", "confidence": 0.9, "facts": []}, "DerivativesAgent", "XRPUSDT")
        self.assertEqual(ag["bias"], "neutral")
        self.assertLessEqual(ag["confidence"], 0.3)
        self.assertFalse(ag["data_ok"])

        syn = validate_synthesizer_output({"decision_on_strategy_signal": "reduce", "size_multiplier": 2.0}, "XRPUSDT")
        self.assertEqual(syn["size_multiplier"], 0.5)

    def test_technical_collector_high_vol_chaos(self):
        dc = DataCollectorSuite()
        tech = dc.build_technical_agent_json(
            "XRPUSDT", {"close_price": 1.0, "ema200": 0.95, "cmo": 40, "atr": 0.04, "atr_avg_20": 0.01, "regime": "IMPULSE_BULL"}
        )
        self.assertEqual(tech["regime"], "high_vol_chaos")
        self.assertTrue(tech["mean_reversion_unsafe"])

    def test_db_and_evaluator_insufficient_sample(self):
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
            tmp_db = tf.name
        try:
            db = DBManager(db_path=tmp_db)
            syn = validate_synthesizer_output({"decision_on_strategy_signal": "confirm", "size_multiplier": 1.0}, "XRPUSDT")
            dc = DataCollectorSuite()
            tech = dc.build_technical_agent_json("XRPUSDT", {"close_price": 1.0, "ema200": 0.95, "cmo": -50, "atr": 0.01, "atr_avg_20": 0.01})
            db.log_agent_signal("XRPUSDT", "BUY", "range", 1.0, True, syn, {"technical": tech})
            db.shutdown()
            rep = evaluate_agents(tmp_db)
            self.assertEqual(rep["total_signals"], 1)
            self.assertEqual(rep["agents"]["technical"]["status"], "insufficient_sample")
        finally:
            if os.path.exists(tmp_db):
                os.remove(tmp_db)


if __name__ == "__main__":
    unittest.main()
