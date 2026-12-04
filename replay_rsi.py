"""
RSI 重播檢查工具：用 Twelve Data 的歷史資料，模擬某段時間每 5 分鐘檢查一次，
印出每次檢查的 RSI（快照／這 5 分鐘內最低～最高），用來核對通知有沒有漏。
用法：在 GitHub Actions 手動執行「rsi-replay」，輸入開始、結束時間（UTC）
"""
import os, sys
from datetime import datetime, timedelta, timezone
import gold_alert as g

start = datetime.strptime(os.environ["REPLAY_START"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
end = datetime.strptime(os.environ["REPLAY_END"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
fmt = "%Y-%m-%d %H:%M:%S"

# 30 分鐘 K 線（到結束時間為止）、1 分鐘 K 線（整段）
d30 = g.http_json(g.TD_BASE + f"&interval=30min&outputsize=200&end_date={end.strftime('%Y-%m-%d%%20%H:%M:%S')}&apikey={g.TWELVE_API_KEY}")
c30 = [(v["datetime"], float(v["close"])) for v in reversed(d30["values"])]
m1 = g.fetch_minute_candles(start - timedelta(minutes=7))

t = start
while t <= end:
    cur_bar = g.bar_start_of(t.strftime(fmt))
    base = [c for c in c30 if c[0] < cur_bar]                       # 已收完的 30 分鐘 K 線
    window = [m for m in m1 if (t - timedelta(minutes=7)).strftime(fmt) <= m["t"] < t.strftime(fmt)]
    p = g.rsi_path(base, window)
    tpe = t.astimezone(g.TAIPEI).strftime("%H:%M")
    print(f"台北 {tpe}　RSI 現在 {p['now']:.2f}　這段最低 {p['min']:.2f}　最高 {p['max']:.2f}　價格 {p['price']}")
    t += timedelta(minutes=5)
