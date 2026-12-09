"""
黃金（XAU/USD）警示小幫手 — 雲端版
=====================================================================
每次執行會檢查四件事，符合就推播到 Discord：
  🔺 賣價（Bid）創今日新高
  🔻 買價（Ask）創今日新低
  🟢 30 分鐘 RSI(14) 跌破 30
  🔴 30 分鐘 RSI(14) 漲破 70
  ⚡ 5 分鐘內急漲／急跌超過 FAST_MOVE_USD 美元（2026-12-04 新增，12-09 關閉，見 FAST_MOVE_ON）
  🔸 近 1 小時新高／新低（2026-12-07 新增，同方向冷卻 HOUR_COOLDOWN_MIN 分鐘；12-09 關閉，見 HOUR_ALERT_ON）

資料來源：
  - Bid／Ask：Swissquote 公開報價（不用註冊、不用金鑰）
  - RSI：Twelve Data 的 30 分鐘 K 線（免費帳號，一天 800 次額度）

由 cron-job.org 每 1 分鐘觸發 GitHub Actions 在雲端執行，電腦關機也照跑（2026-12-07 從 5 分鐘改 1 分鐘）。
  - 瑞士商報價每次都抓（不限次數）：今日新高低、近 1 小時新高低、急漲急跌
  - Twelve Data 有每天 800 次上限，所以只有約每 5 分鐘抓一次：RSI
上一次的紀錄（今天最高／最低、上次什麼時候叫過）存在 state.json。
只用 Python 內建套件，不用另外安裝任何東西。

新高／新低的補強（2026-11-20）：
   除了檢查當下的 Bid／Ask，也會抓「上次檢查到現在」的 1 分鐘 K 線，
   把中間的最高、最低一起算進去，兩次檢查之間的尖刺不會漏掉。
   1 分鐘 K 線是中間價，會用「當下 Swissquote 中間價 − K 線最新收盤」校正，
   再加減半個點差，換算成 Sell（Bid）最高、Buy（Ask）最低的估計值。

RSI 的補強（2026-12-04）：
   同樣用那批 1 分鐘 K 線，算出兩次檢查之間 RSI 的最低、最高，
   中間碰過 30／70 又彈回去也會通知；30 分鐘 K 線慢半拍時用 1 分鐘價格補上。
   詳見 rsi_path()。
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
RSI_ALERT_ON = False        # RSI 通知開關（False = 關掉，也不抓 Twelve Data；2026-12-09 Claire：只要今日新高新低）
RSI_INTERVAL = "30min"      # RSI 用的 K 線週期
RSI_UPPER = 70              # 超買線
RSI_LOWER = 30              # 超賣線
HIGH_LOW_COOLDOWN_MIN = 0   # 新高／新低：同一種提醒幾分鐘內只叫一次（0 = 不冷卻，每次創新高／新低都叫）
FAST_MOVE_ON = False        # 急漲急跌通知開關（False = 關掉；2026-12-09 Claire 說不需要）
FAST_MOVE_USD = 12          # 急漲／急跌：跟約 5 分鐘前的價格比，漲跌超過幾美元就通知
                            # 參考 11/20～12/04 紀錄：≥10 約每天 7 次、≥12 約 4 次、≥15 約 2 次、≥20 約兩天 1 次
HOUR_ALERT_ON = False       # 近 1 小時新高／新低通知開關（False = 關掉；2026-12-09 Claire 說不需要）
HOUR_WINDOW_MIN = 60        # 近 1 小時新高／新低：跟前面幾分鐘比
HOUR_COOLDOWN_MIN = 15      # 近 1 小時新高（或新低）叫過之後，幾分鐘內不再叫同一種（12/07 從 30 改 15）
                            # 參考 12/01～12/04 紀錄：不冷卻約每天 54 則、15 分約 25、30 分約 20、60 分約 15
TD_EVERY_MIN = 4.5          # Twelve Data（RSI）隔幾分鐘才抓一次，守住每天 800 次額度（每次 2 次呼叫 → 約 576 次/天）
HIST_KEEP_MIN = 70          # 自己記錄的瑞士商報價保留幾分鐘（給近 1 小時新高低、急漲急跌用）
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
    # t = K 線開始時間（UTC 字串，例如 "2026-12-04 13:31:00"），RSI 補抓要用它分辨屬於哪一根 30 分鐘 K 線
    return [{"t": v["datetime"], "high": float(v["high"]), "low": float(v["low"]),
             "close": float(v["close"])} for v in values]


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
    """
    RSI 補抓用的 1 分鐘 K 線起點：上次抓 Twelve Data 前 2 分鐘（重疊一點比較保險）
    沒有紀錄或太久以前（剛開盤）→ 只抓最近 10 分鐘
    """
    last = state.get("last_td")
    if not last or minutes_since(last, now_utc) > 60:
        return now_utc - timedelta(minutes=10)
    return datetime.fromisoformat(last) - timedelta(minutes=2)


def record_price(state, bid, ask, now_utc):
    """
    把這次的瑞士商報價記進 state["hist"]（只留最近 HIST_KEEP_MIN 分鐘）
    2026-12-07：近 1 小時新高低、急漲急跌改用這份紀錄，跟「現價」同一個來源。
    以前用 Twelve Data 1 分鐘 K 線再平移校正，它晚幾分鐘更新時整段價格會被平移錯（19:45 誤報的原因）
    """
    hist = [h for h in state.get("hist", []) if minutes_since(h[0], now_utc) <= HIST_KEEP_MIN]
    hist.append([now_utc.isoformat(timespec="seconds"), round(bid, 3), round(ask, 3)])
    state["hist"] = hist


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
    """新高通知：2026-12-07 改成只列一個價格（Sell＝MT4 圖表上的價格），不再標 Sell／Buy"""
    return ("🔺 **黃金創今日新高**\n"
            f"・最高　{fmt(r['bid_high'])}\n"
            f"・前高　{fmt(prev_bid)}")   # 2026-12-09 Claire：不需要現價


def low_msg(r, prev_bid, prev_ask, bid, ask):
    """新低通知：只列一個價格（Sell＝MT4 圖表上的價格）；觸發條件仍是 Buy 創新低"""
    return ("🔻 **黃金創今日新低**\n"
            f"・最低　{fmt(r['bid_low'])}\n"
            f"・前低　{fmt(prev_bid)}")   # 2026-12-09 Claire：不需要現價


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
             f"最高　{fmt(state['bid_high'])}",
             f"最低　{fmt(state.get('bid_low') or state['ask_low'])}"]
    if state.get("last_bid") is not None:
        lines.append(f"收盤　{fmt(state['last_bid'])}"
                     + (f"｜30 分鐘線 RSI {state['last_rsi']:.1f}" if RSI_ALERT_ON and state.get("last_rsi") is not None else ""))
    lines.append("✅ 黃金警示運作正常")
    return "\n".join(lines)


def check_high_low(now_utc, state, bid, ask, quote_time, minute_candles=None, flags=None):
    """
    Sell（Bid）新高、Buy（Ask）新低
    flags：傳一個空 dict 進來，會填入 r（這段期間的高低）、new_high／new_low（有沒有創今日新高／新低），
           給「近 1 小時新高／新低」用，避免同一時間重複叫
    """
    messages = []
    if flags is None:
        flags = {}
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
    flags["r"] = r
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
    flags["new_high"] = r["bid_high"] > state["bid_high"]
    flags["new_low"] = r["ask_low"] < state["ask_low"]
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


def check_hour_high_low(state, flags, bid, ask, now_utc):
    """
    🔸 近 1 小時新高／新低（2026-12-07 新增，同日晚上改版）
    Claire 的需求：價格從今日高點掉下來之後在中間跑，今日新高／新低就不會叫，但她還是想知道行情在動。
    做法：現在的 Sell > 前 1 小時紀錄裡的 Sell 最高 → 近 1 小時新高；
          現在的 Buy < 前 1 小時紀錄裡的 Buy 最低 → 近 1 小時新低（跟今日新高低同一套規則）
      - 「前 1 小時」用 state["hist"]（程式每分鐘自己記的瑞士商報價），要在 record_price 之前呼叫
      - 同時也是今日新高／新低時不叫（今日那則已經叫了）
      - 同一種叫過之後 HOUR_COOLDOWN_MIN 分鐘內不再叫
      - 前面紀錄不滿 40 分鐘（剛開盤、每日休市後）先不叫
    """
    prior = [h for h in state.get("hist", []) if minutes_since(h[0], now_utc) <= HOUR_WINDOW_MIN]
    if len(prior) < 8 or minutes_since(prior[0][0], now_utc) < 40:
        return []
    prior_bid_high = max(h[1] for h in prior)
    prior_bid_low = min(h[1] for h in prior)
    prior_ask_low = min(h[2] for h in prior)

    messages = []
    if (bid > prior_bid_high and not flags.get("new_high")
            and minutes_since(state.get("last_hour_high_alert"), now_utc) >= HOUR_COOLDOWN_MIN - 0.5):
        messages.append("🔸 **黃金 近 1 小時新高**\n"
                        f"・現價　{fmt(bid)}\n"
                        f"・前 1 小時最高　{fmt(prior_bid_high)}")
        state["last_hour_high_alert"] = now_utc.isoformat()
    if (ask < prior_ask_low and not flags.get("new_low")
            and minutes_since(state.get("last_hour_low_alert"), now_utc) >= HOUR_COOLDOWN_MIN - 0.5):
        messages.append("🔹 **黃金 近 1 小時新低**\n"
                        f"・現價　{fmt(bid)}\n"
                        f"・前 1 小時最低　{fmt(prior_bid_low)}")
        state["last_hour_low_alert"] = now_utc.isoformat()
    return messages


def bar_start_of(minute_text):
    """1 分鐘 K 線時間 → 它所屬的 30 分鐘 K 線開始時間（同樣格式的字串）"""
    t = datetime.strptime(minute_text, "%Y-%m-%d %H:%M:%S")
    return t.replace(minute=t.minute - t.minute % 30).strftime("%Y-%m-%d %H:%M:%S")


def rsi_path(candles, minute_candles, live_mid=None, now_utc=None):
    """
    算出「上次檢查到現在」這段期間，30 分鐘線 RSI 的最低、最高和現在的值。

    為什麼要這樣做（2026-12-04 修正）：
      以前只看檢查那一刻的 RSI，兩次檢查中間 RSI 碰到 30／70 又彈回去就會漏掉；
      而且 Twelve Data 的 30 分鐘 K 線有時慢半拍，大漲大跌時 RSI 還停在舊價格。
    做法：
      RSI 只跟「最後一根 K 線的收盤價」有關，收盤價越低 RSI 越低。
      所以把這段期間每一根 30 分鐘 K 線，分別用期間內 1 分鐘 K 線的最低價、最高價
      當成收盤價去算，就能得到這段期間 RSI 的最低點和最高點。
      30 分鐘 K 線缺最新一根（還沒更新）時，用 1 分鐘 K 線自己補上。
    回傳 dict：now／min／max（RSI 值），min_bar／max_bar（發生在哪一根 30 分鐘 K 線），price（現在的價格，Twelve Data 中間價）
    """
    times = [t for t, _ in candles]
    closes = [c for _, c in candles]

    # 1 分鐘 K 線依所屬的 30 分鐘 K 線分組
    groups = {}
    for m in minute_candles or []:
        groups.setdefault(bar_start_of(m["t"]), []).append(m)

    # 1 分鐘資料如果也慢了（最新一根超過 3 分鐘前），用瑞士商即時中間價補一個點
    if live_mid is not None and now_utc is not None:
        latest = max((m["t"] for m in minute_candles or []), default=None)
        stale = latest is None or (
            now_utc - datetime.strptime(latest, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        ).total_seconds() > 3 * 60 + 60   # 1 分鐘 K 線的時間是「開始時間」，所以多給 1 分鐘
        if stale:
            t = now_utc.replace(second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
            groups.setdefault(bar_start_of(t), []).append(
                {"t": t, "high": live_mid, "low": live_mid, "close": live_mid})

    # 30 分鐘 K 線缺最新幾根 → 用 1 分鐘 K 線補上（收盤＝那根裡最後一分鐘的收盤）
    for bt in sorted(groups):
        if not times or bt > times[-1]:
            times.append(bt)
            closes.append(groups[bt][-1]["close"])
    # 最新一根的收盤價改用最新的 1 分鐘價格（比 30 分鐘 K 線即時）
    if groups and max(groups) == times[-1]:
        closes[-1] = groups[times[-1]][-1]["close"]

    rsi_now = calc_rsi(closes, RSI_LEN)[-1]
    result = {"now": rsi_now, "min": rsi_now, "max": rsi_now,
              "min_bar": times[-1] if times else None, "max_bar": times[-1] if times else None,
              "price": closes[-1] if closes else None}
    if rsi_now is None:
        return result

    # 逐根算：用這段期間的最低價／最高價當收盤，得到 RSI 的最低／最高
    for bt, ms in groups.items():
        if bt not in times:
            continue
        i = times.index(bt)
        base = closes[:i]
        lo = calc_rsi(base + [min(m["low"] for m in ms)], RSI_LEN)[-1]
        hi = calc_rsi(base + [max(m["high"] for m in ms)], RSI_LEN)[-1]
        if lo is not None and lo < result["min"]:
            result["min"], result["min_bar"] = lo, bt
        if hi is not None and hi > result["max"]:
            result["max"], result["max_bar"] = hi, bt
    return result


def check_rsi(state, candles, minute_candles=None, live=None, now_utc=None):
    """
    30 分鐘 RSI 穿越 30／70
    minute_candles：上次檢查到現在的 1 分鐘 K 線，用來補抓兩次檢查中間的 RSI 最低／最高
    live：(bid, ask) 瑞士商即時報價，用來顯示價格、以及 1 分鐘資料慢了的時候補位
    """
    messages = []
    live_mid = (live[0] + live[1]) / 2 if live else None
    p = rsi_path(candles, minute_candles, live_mid, now_utc)
    now_rsi = p["now"]
    if now_rsi is None:
        return messages

    # 用「區間」判斷：low = 低於 30、high = 高於 70、mid = 中間
    # 這段期間只要 RSI 碰過 30 以下（或 70 以上），而上次檢查不在那個區間 → 提醒
    # 同一根 30 分鐘 K 線只叫一次，避免來回穿越洗版
    zone = "low" if now_rsi < RSI_LOWER else "high" if now_rsi > RSI_UPPER else "mid"
    prev_zone = state.get("rsi_zone", "mid")
    price_text = fmt(live[0]) if live else fmt(p['price'])   # 只列一個價格（Sell）

    if p["min"] < RSI_LOWER and prev_zone != "low" and state.get("rsi_low_bar") != p["min_bar"]:
        back = "" if zone == "low" else f"，目前已回到 {now_rsi:.1f}"
        messages.append(f"🟢 **黃金 30 分鐘線 RSI 跌破 {RSI_LOWER}（超賣）**\n"
                        f"・RSI 最低 {p['min']:.1f}{back}")   # 2026-12-09 Claire：不需要現價，看 MT4
        state["rsi_low_bar"] = p["min_bar"]
    if p["max"] > RSI_UPPER and prev_zone != "high" and state.get("rsi_high_bar") != p["max_bar"]:
        back = "" if zone == "high" else f"，目前已回到 {now_rsi:.1f}"
        messages.append(f"🔴 **黃金 30 分鐘線 RSI 漲破 {RSI_UPPER}（超買）**\n"
                        f"・RSI 最高 {p['max']:.1f}{back}")   # 2026-12-09 Claire：不需要現價，看 MT4
        state["rsi_high_bar"] = p["max_bar"]

    state["rsi_zone"] = zone
    state["last_rsi"] = round(now_rsi, 2)
    state["last_rsi_range"] = [round(p["min"], 2), round(p["max"], 2)]
    return messages


def check_fast_move(state, bid, ask, now_utc):
    """
    ⚡ 急漲／急跌（2026-12-04 新增，12-07 改成跟紀錄裡約 5 分鐘前的價格比）
    用中間價比較；找不到 4～7 分鐘前的紀錄（漏跑、剛開盤）就不比，避免誤判
    同方向 5 分鐘內只叫一次（每分鐘檢查，不然同一波會連叫好幾次）
    要在 record_price 之前呼叫
    """
    cands = [h for h in state.get("hist", []) if 4 <= minutes_since(h[0], now_utc) <= 7]
    if not cands:
        return []
    ref = min(cands, key=lambda h: abs(minutes_since(h[0], now_utc) - 5))
    gap = minutes_since(ref[0], now_utc)
    change = (bid + ask) / 2 - (ref[1] + ref[2]) / 2
    if abs(change) < FAST_MOVE_USD:
        return []
    key = "last_fast_up" if change > 0 else "last_fast_down"
    if minutes_since(state.get(key), now_utc) < 4.5:
        return []
    state[key] = now_utc.isoformat()
    icon, word = ("⚡🔺", "急漲") if change > 0 else ("⚡🔻", "急跌")
    return [f"{icon} **黃金 {gap:.0f} 分鐘內{word} {abs(change):.1f} 美元**\n"
            f"・{gap:.0f} 分鐘前　{fmt(ref[1])}\n"
            f"・現價　　　{fmt(bid)}"]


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
        send_discord([f"✅ 黃金警示測試成功！目前 {fmt(bid)}／30 分鐘線 RSI {rsi:.1f}",
                      "（以下是新格式範例，數字是今天目前的高低點，不是真的觸發）",
                      high_msg(r, r["bid_high"], r["ask_high"], bid, ask),
                      low_msg(r, r["bid_low"], r["ask_low"], bid, ask)], now_utc)
        print("測試訊息已送出")
        return

    state = load_state()
    messages = []

    # 兩個資料來源分開處理：一個壞掉，另一個照常運作
    live = None              # 瑞士商即時報價 (bid, ask)，RSI 也要用
    market_closed = False    # 瑞士商報價抓得到、但超過 15 分鐘沒更新 = 休市中
    try:
        bid, ask, qt = fetch_bid_ask()
        state.pop("err_Swissquote", None)
        if (now_utc - qt).total_seconds() <= 15 * 60:
            live = (bid, ask)
        else:
            market_closed = True
        if live and FAST_MOVE_ON:   # 休市時不比；開關關掉時也不比
            messages += check_fast_move(state, bid, ask, now_utc)
        # 今日新高低：每分鐘檢查，直接用瑞士商報價（不再用 Twelve Data 1 分鐘 K 線平移補強）
        flags = {}
        messages += check_high_low(now_utc, state, bid, ask, qt, [], flags)
        if live:
            if HOUR_ALERT_ON:   # 開關關掉時不叫近 1 小時新高低
                messages += check_hour_high_low(state, flags, bid, ask, now_utc)
            record_price(state, bid, ask, now_utc)
    except Exception as e:
        messages += error_notice(state, "Swissquote", e, now_utc)

    # RSI（Twelve Data）：約每 5 分鐘才抓一次，守住每天 800 次額度
    # 休市時跳過：Twelve Data 休市資料還會微微跳動，RSI 卡在 30／70 附近時會誤報（2026-12-05 週六 21:45）
    # 瑞士商整個抓不到時不算休市，RSI 照常檢查
    if not RSI_ALERT_ON:
        pass   # RSI 通知關閉中，不檢查
    elif market_closed:
        print("休市中，跳過 RSI 檢查")
    elif minutes_since(state.get("last_td"), now_utc) >= TD_EVERY_MIN:
        try:
            minute_candles = fetch_minute_candles(minute_start(now_utc, state))
            state.pop("err_TwelveData1m", None)
        except Exception as e:
            minute_candles = []
            messages += error_notice(state, "TwelveData1m", e, now_utc)
        try:
            messages += check_rsi(state, fetch_rsi_candles(), minute_candles, live, now_utc)
            state.pop("err_TwelveData", None)
        except Exception as e:
            messages += error_notice(state, "TwelveData", e, now_utc)
        state["last_td"] = now_utc.isoformat()

    if messages:
        send_discord(messages, now_utc)
        print("已推播：\n" + "\n".join(messages))
    else:
        print(f"沒有觸發。今日 Bid 高 {state.get('bid_high')}／Ask 低 {state.get('ask_low')}／RSI {state.get('last_rsi')}"
              f"（上次 RSI 區間 {state.get('last_rsi_range')}）")

    save_state(state)


if __name__ == "__main__":
    main()
