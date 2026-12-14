from __future__ import annotations
import argparse
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.request
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
SERVICE_NAME = os.getenv("WATCHDOG_SERVICE_NAME", "alphascalp-bot")
APP_LOG = BASE_DIR / "app.log"
DB_PATH = BASE_DIR / "trades.db"
ALERT_STATE_FILE = Path("/tmp/alphascalp_watchdog_state.json")


def send_telegram(text: str, reply_markup: dict | None = None) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Missing TELEGRAM_TOKEN or TELEGRAM_CHAT_ID")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    body: dict = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "Markdown",
    }
    if reply_markup:
        body["reply_markup"] = reply_markup
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as e:
        print(f"Telegram send error: {e}")
        return False


def is_service_active() -> bool:
    try:
        res = subprocess.run(
            ["systemctl", "is-active", "--quiet", SERVICE_NAME],
            timeout=5,
        )
        return res.returncode == 0
    except Exception:
        return False


def log_age_minutes() -> float:
    if not APP_LOG.exists():
        return 9999.0
    return (time.time() - APP_LOG.stat().st_mtime) / 60.0


def load_alert_state() -> dict:
    if ALERT_STATE_FILE.exists():
        try:
            return json.loads(ALERT_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"alerting": False, "last_alert_ts": 0.0}


def save_alert_state(state: dict) -> None:
    try:
        ALERT_STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    except Exception:
        pass


def run_check(max_stale_minutes: float = 10.0) -> None:
    active = is_service_active()
    age_min = log_age_minutes()
    healthy = active and (age_min <= max_stale_minutes)
    state = load_alert_state()

    if not healthy:
        reason = []
        if not active:
            reason.append(f"Service `{SERVICE_NAME}` ไม่ทำงาน")
        if age_min > max_stale_minutes:
            reason.append(f"`app.log` ไม่อัปเดตมา `{age_min:.1f}` นาที (อาจค้าง)")

        # Attempt automatic recovery restart
        subprocess.run(["sudo", "systemctl", "restart", SERVICE_NAME], timeout=15)
        now = time.time()
        if not state.get("alerting") or (now - float(state.get("last_alert_ts", 0))) >= 1800:
            msg = (
                f"🚨 *[WATCHDOG ALERT - บอทผิดปกติ]*\n"
                f"• *สาเหตุ:* {', '.join(reason)}\n"
                f"• *การแก้ไข:* Watchdog สั่ง `restart {SERVICE_NAME}` ให้อัตโนมัติแล้ว กรุณาตรวจ `/status`"
            )
            send_telegram(msg)
            save_alert_state({"alerting": True, "last_alert_ts": now})
    else:
        if state.get("alerting"):
            send_telegram(
                f"✅ *[WATCHDOG RECOVERED]*\n"
                f"บริการ `{SERVICE_NAME}` กลับมาทำงานปกติแล้ว (`app.log` อัปเดตล่าสุด `{age_min:.1f}` นาทีที่แล้ว)"
            )
            save_alert_state({"alerting": False, "last_alert_ts": 0.0})


def run_heartbeat() -> None:
    active = is_service_active()
    age_min = log_age_minutes()
    status_str = "🟢 Active (24/7)" if active else "🔴 Inactive / Down"

    equity_str = "N/A"
    api_str = "N/A"
    if APP_LOG.exists():
        try:
            tail_lines = APP_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()[-400:]
            for line in reversed(tail_lines):
                if equity_str == "N/A" and "Verified Equity:" in line:
                    m = re.search(r"Verified Equity:\s*([0-9.]+)\s*USD", line)
                    if m:
                        equity_str = f"${m.group(1)} USD"
                if api_str == "N/A" and "BYBIT API CHECK" in line:
                    m = re.search(r"\(([0-9.]+)\s*days remaining\)", line)
                    if m:
                        api_str = f"เหลือ {m.group(1)} วัน"
                if equity_str != "N/A" and api_str != "N/A":
                    break
        except Exception:
            pass

    counts = {"trades": 0, "agent_signals": 0, "decisions": 0}
    if DB_PATH.exists():
        try:
            conn = sqlite3.connect(str(DB_PATH))
            for tbl in counts:
                counts[tbl] = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            conn.close()
        except Exception:
            pass

    msg = (
        f"💓 *[AlphaScalp Heartbeat — รายงานสถานะประจำรอบ]*\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"• *สถานะระบบ:* {status_str}\n"
        f"• *อัปเดต Log ล่าสุด:* `{age_min:.1f}` นาทีที่แล้ว\n"
        f"• *Equity ล่าสุด:* `{equity_str}`\n"
        f"• *Bybit API Key:* `{api_str}`\n"
        f"• *สถิติสะสม:* Trades=`{counts['trades']}` | Shadow AI=`{counts['agent_signals']}` | Ticks=`{counts['decisions']}`\n"
        f"_(ระบบส่งเตือนอัตโนมัติเวลา 08:00 และ 20:00 น. — ถ้าไม่ได้รับแปลว่าเครื่องมีปัญหา)_"
    )
    ok = send_telegram(msg)
    print(f"Heartbeat sent: {ok}")


def run_review_4w() -> None:
    """Send 4-week performance summary with interactive Go-Live / Continue-Paper buttons."""
    closed_pnls: list[float] = []
    shadow_count = 0
    ticks_count = 0
    if DB_PATH.exists():
        try:
            conn = sqlite3.connect(str(DB_PATH))
            rows = conn.execute("SELECT pnl FROM trades WHERE type NOT LIKE 'ENTRY%'").fetchall()
            closed_pnls = [float(r[0] or 0.0) for r in rows]
            shadow_count = conn.execute("SELECT COUNT(*) FROM agent_signals").fetchone()[0]
            ticks_count = conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
            conn.close()
        except Exception:
            pass

    total_trades = len(closed_pnls)
    wins = [p for p in closed_pnls if p > 0]
    losses = [p for p in closed_pnls if p < 0]
    win_rate = (len(wins) / total_trades * 100.0) if total_trades else 0.0
    net_pnl = sum(closed_pnls)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)

    msg = (
        f"📊 *[ครบกำหนด 4 สัปดาห์: รายงานผล AlphaScalp Donchian 4H]*\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"• *จำนวนไม้ที่ปิดแล้ว (Paper):* `{total_trades}` ไม้ (ชนะ `{len(wins)}` / แพ้ `{len(losses)}`)\n"
        f"• *Win Rate:* `{win_rate:.1f}%`\n"
        f"• *Profit Factor:* `{pf:.2f}`\n"
        f"• *Net PnL จำลอง:* `{net_pnl:+.4f} USDT`\n"
        f"• *Shadow AI Signals:* `{shadow_count}` | *Ticks:* `{ticks_count}`\n\n"
        f"👇 *กรุณากดเลือกการดำเนินการต่อได้เลยครับ:*"
    )
    buttons = {
        "inline_keyboard": [
            [{"text": "🚀 เปิดเทรดเงินจริง (Live Trading)", "callback_data": "review_go_live"}],
            [{"text": "🧪 ทดสอบระบบต่อ (Paper Mode)", "callback_data": "review_continue_paper"}],
        ]
    }
    ok = send_telegram(msg, reply_markup=buttons)
    print(f"4-week review sent: {ok}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="AlphaScalp Watchdog & Heartbeat")
    parser.add_argument("--check", action="store_true", help="Check service health and restart/alert if down")
    parser.add_argument("--heartbeat", action="store_true", help="Send periodic heartbeat summary to Telegram")
    parser.add_argument("--review-4w", action="store_true", help="Send 4-week review with Go-Live/Continue buttons")
    args = parser.parse_args()

    if args.check:
        run_check()
    if args.heartbeat:
        run_heartbeat()
    if args.review_4w:
        run_review_4w()
    if not args.check and not args.heartbeat and not args.review_4w:
        parser.print_help()
