"""
黃金（XAU/USD）警示小幫手 — 雲端版
=====================================================================
每次執行會檢查四件事，符合就推播到 Discord：
  🔺 賣價（Bid）創今日新高
  🔻 買價（Ask）創今日新低
  🟢 30 分鐘 RSI(14) 跌破 30
  🔴 30 分鐘 RSI(14) 漲破 70

資料來源：
  - Bid／Ask：Swissquote 公開報價（不用註冊、不用金鑰）
  - RSI：Twelve Data 的 30 分鐘 K 線（免費帳號，一天 800 次額度）

由 GitHub Actions 每 5 分鐘在雲端執行一次，電腦關機也照跑。
上一次的紀錄（今天最高／最低、上次什麼時候叫過）存在 state.json。
只用 Python 內建套件，不用另外安裝任何東西。

新高／新低的補強（2026-11-20）：
   除了檢查當下的 Bid／Ask，也會抓「上次檢查到現在」的 1 分鐘 K 線，
   把中間的最高、最低一起算進去，兩次檢查之間的尖刺不會漏掉。
   1 分鐘 K 線是中間價，會用「當下 Swissquote 中間價 − K 線最新收盤」校正，
   再加減半個點差，換算成 Sell（Bid）最高、Buy（Ask）最低的估計值。
=====================================================================
"""

import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# ---------- 可以自己調整的設定 ----------
RSI_LEN = 14                # RSI 期數
RSI_INTERVAL = "30min"      # RSI 用的 K 線週期
RSI_UPPER = 70              # 超買線
RSI_LOWER = 30              # 超賣線
HIGH_LOW_COOLDOWN_MIN = 0   # 新高／新低：同一種提醒幾分鐘內只叫一次（0 = 不冷卻，每次創新高／新低都叫）
SQ_PROFILE = "prime"        # Swissquote 報價等級（premium／prime／elite，價差略有不同）

# ---------- 金鑰：從環境變數讀（GitHub 加密欄位），不寫死在程式裡 ----------
TWELVE_API_KEY = os.environ.get("TWELVE_API_KEY", "")
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "")

SQ_URL = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD"
TD_URL = ("https://api.twelvedata.com/time_series?symbol=XAU/USD"
          f"&interval={RSI_INTERVAL}&outputsize=200&timezone=UTC&apikey=")
TD_BASE = "https://api.twelvedata.com/time_series?symbol=XAU/USD&timezone=UTC"

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
TAIPEI = ZoneInfo("Asia/Taipei")
NEW_YORK = ZoneInfo("America/New_York")


# =====================================================================
# 小工具
# =====================================================================
def http_json(url, headers=None, data=None):
    """送出網路請求，回傳 JSON"""
    h = {"User-Agent": "gold-alert-bot"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h, data=data)
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read().decode("utf-8")
        return json.loads(body) if body else {}


def trading_day_start(now_utc):
    """
    今天的起點 = 最近一次紐約時間 17:00（國際黃金市場的換日時間）
    換算台北時間：冬令約早上 06:00、夏令約早上 05:00，跟 MT4 的日線一致
    """
    ny_now = now_utc.astimezone(NEW_YORK)
    start = ny_now.replace(hour=17, minute=0, second=0, microsecond=0)
    if ny_now < start:
        start -= timedelta(days=1)
    return start.astimezone(timezone.utc)


def fetch_bid_ask():
    """跟 Swissquote 抓黃金現在的 Bid 和 Ask，回傳 (bid, ask, 報價時間)"""
    data = http_json(SQ_URL)
    # 優先用 Swissquote 自家平台的報價
    feeds = sorted(data, key=lambda d: d.get("topo", {}).get("platform") != "SwissquoteLtd")
    for feed in feeds:
        for p in feed.get("spreadProfilePrices", []):
            if p.get("spreadProfile") == SQ_PROFILE:
                ts = datetime.fromtimestamp(feed["ts"] / 1000, tz=timezone.utc)
                return float(p["bid"]), float(p["ask"]), ts
    # 找不到指定等級就用第一筆
    feed = feeds[0]
    p = feed["spreadProfilePrices"][0]
    return float(p["bid"]), float(p["ask"]), datetime.fromtimestamp(feed["ts"] / 1000, tz=timezone.utc)


def fetch_rsi_candles():
    """跟 Twelve Data 抓 30 分鐘 K 線，回傳由舊到新的 [(K線時間, 收盤價), ...]"""
    data = http_json(TD_URL + TWELVE_API_KEY)
    if data.get("status") != "ok":
        raise RuntimeError(f"Twelve Data 錯誤：{data.get('message')}")
    values = list(reversed(data["values"]))   # 原本是新到舊，翻成舊到新
    return [(v["datetime"], float(v["close"])) for v in values]


def fetch_minute_candles(start_utc):
    """
    跟 Twelve Data 抓從 start_utc 到現在的 1 分鐘 K 線（中間價）
    回傳由舊到新的 [{"high":…, "low":…, "close":…}, ...]；沒有資料回傳空清單
    """
    start = start_utc.strftime("%Y-%m-%d%%20%H:%M:%S")
    url = f"{TD_BASE}&interval=1min&outputsize=1500&start_date={start}&apikey={TWELVE_API_KEY}"
    data = http_json(url)
    if data.get("status") != "ok":
        # 時間範圍內沒有資料（例如休市）不算錯誤
        if "No data" in str(data.get("message", "")):
            return []
        raise RuntimeError(f"Twelve Data 錯誤：{data.get('message')}")
    values = list(reversed(data["values"]))
    return [{"high": float(v["high"]), "low": float(v["low"]), "close": float(v["close"])} for v in values]


def calc_rsi(closes, length):
    """
    標準 RSI（Wilder 平滑法，跟 MT4／TradingView 同一種算法）
    回傳每根 K 線對應的 RSI 清單，前面資料不足的位置是 None
    """
    rsi = [None] * len(closes)
    if len(closes) <= length:
        return rsi
    gains, losses = 0.0, 0.0
    for i in range(1, length + 1):
        diff = closes[i] - closes[i - 1]
        gains += max(diff, 0)
        losses += max(-diff, 0)
    avg_gain, avg_loss = gains / length, losses / length

    def to_rsi(g, l):
        return 100.0 if l == 0 else 100 - 100 / (1 + g / l)

    rsi[length] = to_rsi(avg_gain, avg_loss)
    for i in range(length + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (length - 1) + max(diff, 0)) / length
        avg_loss = (avg_loss * (length - 1) + max(-diff, 0)) / length
        rsi[i] = to_rsi(avg_gain, avg_loss)
    return rsi


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def minutes_since(iso_text, now_utc):
    if not iso_text:
        return 10**9
    return (now_utc - datetime.fromisoformat(iso_text)).total_seconds() / 60


def send_discord(messages, now_utc):
    """把這次所有提醒合成一則訊息送到 Discord"""
    tpe = now_utc.astimezone(TAIPEI).strftime("%m/%d %H:%M")
    text = "\n".join(messages) + f"\n-# 台北時間 {tpe}"
    payload = json.dumps({"username": "黃金警示", "content": text}).encode("utf-8")
    http_json(DISCORD_WEBHOOK, data=payload, headers={"Content-Type": "application/json"})


def fmt(x):
    return f"{x:,.2f}"


# =====================================================================
# 判斷邏輯（不碰網路，方便測試）
# =====================================================================
def minute_start(now_utc, state):
    """這次要抓 1 分鐘 K 線的起點：新的一天從開盤抓；否則從上次檢查前 2 分鐘抓（重疊一點比較保險）"""
    day_start = trading_day_start(now_utc)
    if (state.get("day") != day_start.isoformat() or not state.get("last_check")
            or state.get("bid_high") is None):
        return day_start
    return max(day_start, datetime.fromisoformat(state["last_check"]) - timedelta(minutes=2))


def range_bid_ask(bid, ask, minute_candles):
    """
    把 1 分鐘 K 線（中間價）換算成這段期間的 Sell、Buy 各自的最高與最低
    回傳 dict：bid_high／bid_low（Sell）、ask_high／ask_low（Buy），一定把當下的 Bid／Ask 也算進去
    """
    spread = ask - bid
    mid_hi = mid_lo = (bid + ask) / 2
    if minute_candles:
        offset = (bid + ask) / 2 - minute_candles[-1]["close"]   # 兩家報價的差距，自動校正
        mid_hi = max(mid_hi, max(c["high"] for c in minute_candles) + offset)
        mid_lo = min(mid_lo, min(c["low"] for c in minute_candles) + offset)
    # 中間價 ± 半個點差 = Sell／Buy
    return {"bid_high": round(mid_hi - spread / 2, 3), "ask_high": round(mid_hi + spread / 2, 3),
            "bid_low": round(mid_lo - spread / 2, 3), "ask_low": round(mid_lo + spread / 2, 3)}


def high_msg(r, prev_bid, prev_ask, bid, ask):
    """新高通知：Sell、Buy 兩邊都列，方便直接對照 MT4"""
    return ("🔺 **黃金創今日新高**\n"
            f"・最高　Sell {fmt(r['bid_high'])}｜Buy {fmt(r['ask_high'])}\n"
            f"・前高　Sell {fmt(prev_bid)}｜Buy {fmt(prev_ask)}\n"
            f"・現價　Sell {fmt(bid)}｜Buy {fmt(ask)}")


def low_msg(r, prev_bid, prev_ask, bid, ask):
    """新低通知：Sell、Buy 兩邊都列"""
    return ("🔻 **黃金創今日新低**\n"
            f"・最低　Sell {fmt(r['bid_low'])}｜Buy {fmt(r['ask_low'])}\n"
            f"・前低　Sell {fmt(prev_bid)}｜Buy {fmt(prev_ask)}\n"
            f"・現價　Sell {fmt(bid)}｜Buy {fmt(ask)}")


def daily_summary(state):
    """
    昨日摘要：每天早上換日時送一則
    有收到 = 系統正常運作；哪天早上沒收到，代表系統可能停了
    （週末休市那天沒有交易，就不送）
    """
    if not state.get("day") or state.get("bid_high") is None or not state.get("traded", True):
        return None
    label = datetime.fromisoformat(state["day"]).astimezone(TAIPEI).strftime("%m/%d")
    lines = [f"📊 **黃金 {label} 摘要**",
             f"最高　Sell {fmt(state['bid_high'])}｜Buy {fmt(state.get('ask_high') or state['bid_high'])}",
             f"最低　Sell {fmt(state.get('bid_low') or state['ask_low'])}｜Buy {fmt(state['ask_low'])}"]
    if state.get("last_bid") is not None:
        lines.append(f"收盤 Sell {fmt(state['last_bid'])}／Buy {fmt(state['last_ask'])}"
                     + (f"｜30 分鐘線 RSI {state['last_rsi']:.1f}" if state.get("last_rsi") is not None else ""))
    lines.append("✅ 黃金警示運作正常")
    return "\n".join(lines)


def check_high_low(now_utc, state, bid, ask, quote_time, minute_candles=None):
    """Sell（Bid）新高、Buy（Ask）新低"""
    messages = []
    # 報價超過 15 分鐘沒更新 = 休市中（週末、每日休市時段）
    stale = (now_utc - quote_time).total_seconds() > 15 * 60

    day_key = trading_day_start(now_utc).isoformat()
    if state.get("day") != day_key:
        # ---------- 換日：先送昨日摘要（也是「系統還活著」的確認），再開始新的一天 ----------
        summary = daily_summary(state)
        if summary:
            messages.append(summary)
        state.update(day=day_key, bid_high=None, ask_high=None, bid_low=None, ask_low=None, traded=False)

    if stale:
        return messages

    r = range_bid_ask(bid, ask, minute_candles or [])
    state.update(last_check=now_utc.isoformat(), last_bid=bid, last_ask=ask, traded=True)

    if state.get("bid_high") is None or state.get("ask_low") is None:
        # 今天第一次有報價：用開盤到現在的高低點當起點，不發提醒，避免一開盤就叫
        state.update(r)
        return messages

    # 舊紀錄只有 Sell 高、Buy 低：另一邊先用當下點差推算補上
    spread = ask - bid
    if state.get("ask_high") is None:
        state["ask_high"] = round(state["bid_high"] + spread, 3)
    if state.get("bid_low") is None:
        state["bid_low"] = round(state["ask_low"] - spread, 3)

    # 觸發條件不變：Sell 創新高、Buy 創新低
    if r["bid_high"] > state["bid_high"]:
        if minutes_since(state.get("last_high_alert"), now_utc) >= HIGH_LOW_COOLDOWN_MIN:
            messages.append(high_msg(r, state["bid_high"], state["ask_high"], bid, ask))
            state["last_high_alert"] = now_utc.isoformat()
    if r["ask_low"] < state["ask_low"]:
        if minutes_since(state.get("last_low_alert"), now_utc) >= HIGH_LOW_COOLDOWN_MIN:
            messages.append(low_msg(r, state["bid_low"], state["ask_low"], bid, ask))
            state["last_low_alert"] = now_utc.isoformat()

    # 四個數字各自更新成今日最高／最低
    for k in ("bid_high", "ask_high"):
        state[k] = max(state[k], r[k])
    for k in ("bid_low", "ask_low"):
        state[k] = min(state[k], r[k])

    return messages


def check_rsi(state, candles):
    """30 分鐘 RSI 穿越 30／70；最後一根是還沒收完的 K 線，跟看盤軟體一樣即時變動"""
    messages = []
    closes = [c for _, c in candles]
    rsi = calc_rsi(closes, RSI_LEN)
    if len(rsi) < 2 or rsi[-1] is None or rsi[-2] is None:
        return messages

    bar_time = candles[-1][0]              # 目前這根 30 分鐘 K 線的時間
    now_rsi = rsi[-1]
    price = closes[-1]

    # 用「區間」判斷：low = 低於 30、high = 高於 70、mid = 中間
    # 跟「上一次檢查時的區間」比，從別的區間進到 low／high 就提醒
    # → 就算中間有幾次檢查漏跑，下一次檢查也會補發，不會錯過
    zone = "low" if now_rsi < RSI_LOWER else "high" if now_rsi > RSI_UPPER else "mid"
    prev_zone = state.get("rsi_zone", "mid")

    if zone == "low" and prev_zone != "low" and state.get("rsi_low_bar") != bar_time:
        messages.append(f"🟢 **黃金 30 分鐘線 RSI 跌破 {RSI_LOWER}（超賣）**：RSI {now_rsi:.1f}，價格 {fmt(price)}")
        state["rsi_low_bar"] = bar_time
    if zone == "high" and prev_zone != "high" and state.get("rsi_high_bar") != bar_time:
        messages.append(f"🔴 **黃金 30 分鐘線 RSI 漲破 {RSI_UPPER}（超買）**：RSI {now_rsi:.1f}，價格 {fmt(price)}")
        state["rsi_high_bar"] = bar_time

    state["rsi_zone"] = zone
    state["last_rsi"] = round(now_rsi, 2)
    return messages


def error_notice(state, source, err, now_utc):
    """資料來源出錯時，一天最多提醒一次，避免洗版"""
    key = f"err_{source}"
    print(f"{source} 出錯：{err}")
    if minutes_since(state.get(key), now_utc) >= 24 * 60:
        state[key] = now_utc.isoformat()
        return [f"⚠️ 黃金警示的 {source} 資料抓取失敗（{str(err)[:120]}），這部分提醒暫時停擺，請告訴 Claude 檢查"]
    return []


# =====================================================================
# 主流程
# =====================================================================
def main():
    if not TWELVE_API_KEY or not DISCORD_WEBHOOK:
        sys.exit("缺少 TWELVE_API_KEY 或 DISCORD_WEBHOOK，請到 GitHub Secrets 設定")

    now_utc = datetime.now(timezone.utc)

    # 測試模式：手動執行時勾選，直接送一則測試訊息確認 Discord 收得到
    if os.environ.get("TEST_MODE") == "true":
        bid, ask, _ = fetch_bid_ask()
        candles = fetch_rsi_candles()
        rsi = calc_rsi([c for _, c in candles], RSI_LEN)[-1]
        # 順便附上新高／新低通知的格式範例（用今天的紀錄當數字）
        st = load_state()
        r = {"bid_high": st.get("bid_high") or bid, "ask_high": st.get("ask_high") or ask,
             "bid_low": st.get("bid_low") or bid, "ask_low": st.get("ask_low") or ask}
        send_discord([f"✅ 黃金警示測試成功！目前 Sell {fmt(bid)}／Buy {fmt(ask)}／30 分鐘線 RSI {rsi:.1f}",
                      "（以下是新格式範例，數字是今天目前的高低點，不是真的觸發）",
                      high_msg(r, r["bid_high"], r["ask_high"], bid, ask),
                      low_msg(r, r["bid_low"], r["ask_low"], bid, ask)], now_utc)
        print("測試訊息已送出")
        return

    state = load_state()
    messages = []

    # 兩個資料來源分開處理：一個壞掉，另一個照常運作
    try:
        bid, ask, qt = fetch_bid_ask()
        state.pop("err_Swissquote", None)
        # 1 分鐘 K 線抓不到也沒關係，退回只用當下報價判斷
        try:
            minute_candles = fetch_minute_candles(minute_start(now_utc, state))
            state.pop("err_TwelveData1m", None)
        except Exception as e:
            minute_candles = []
            messages += error_notice(state, "TwelveData1m", e, now_utc)
        messages += check_high_low(now_utc, state, bid, ask, qt, minute_candles)
    except Exception as e:
        messages += error_notice(state, "Swissquote", e, now_utc)

    try:
        messages += check_rsi(state, fetch_rsi_candles())
        state.pop("err_TwelveData", None)
    except Exception as e:
        messages += error_notice(state, "TwelveData", e, now_utc)

    if messages:
        send_discord(messages, now_utc)
        print("已推播：\n" + "\n".join(messages))
    else:
        print(f"沒有觸發。今日 Bid 高 {state.get('bid_high')}／Ask 低 {state.get('ask_low')}／RSI {state.get('last_rsi')}")

    save_state(state)


if __name__ == "__main__":
    main()
