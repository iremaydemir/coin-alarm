#!/usr/bin/env python3
"""
Coin Alarm
coins.txt içindeki coinlerin son WINDOW_MIN dakikadaki değişimine bakar,
THRESHOLD_PCT yüzdesinden fazla yükselenleri Telegram'a bildirir.

Fiyat kaynağı: coin hangi borsada bulunursa (sırayla Binance, OKX, Bybit,
Gate, MEXC, KuCoin). Ek paket gerektirmez, sadece Python standart kütüphanesi.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

THRESHOLD = float(os.environ.get("THRESHOLD_PCT", "10"))
WINDOW = int(os.environ.get("WINDOW_MIN", "15"))
COOLDOWN = int(os.environ.get("COOLDOWN_MIN", "60"))
QUOTE = os.environ.get("QUOTE", "USDT").upper()
TEST_MODE = os.environ.get("TEST_MODE", "").strip().lower() == "true"
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

STATE_FILE = "state.json"
COINS_FILE = "coins.txt"
LIMIT = WINDOW + 5  # birkaç fazladan 1 dakikalık mum


# ---------------------------------------------------------------- yardımcılar
def http_json(url, data=None):
    req = urllib.request.Request(
        url, data=data, headers={"User-Agent": "Mozilla/5.0 (coin-alarm)"}
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def fmt_price(p):
    return f"{p:.6g}"


# ------------------------------------------------------------- borsa kaynakları
# Her fonksiyon [(zaman_ms, açılış, kapanış), ...] döndürür.
def src_binance(c):
    d = http_json(
        "https://data-api.binance.vision/api/v3/klines"
        f"?symbol={c}{QUOTE}&interval=1m&limit={LIMIT}"
    )
    return [(int(k[0]), float(k[1]), float(k[4])) for k in d]


def src_okx(c):
    d = http_json(
        "https://www.okx.com/api/v5/market/candles"
        f"?instId={c}-{QUOTE}&bar=1m&limit={LIMIT}"
    )
    if d.get("code") != "0":
        raise ValueError(d.get("msg"))
    return [(int(k[0]), float(k[1]), float(k[4])) for k in d["data"]]


def src_bybit(c):
    d = http_json(
        "https://api.bybit.com/v5/market/kline"
        f"?category=spot&symbol={c}{QUOTE}&interval=1&limit={LIMIT}"
    )
    if d.get("retCode") != 0:
        raise ValueError(d.get("retMsg"))
    return [(int(k[0]), float(k[1]), float(k[4])) for k in d["result"]["list"]]


def src_gate(c):
    d = http_json(
        "https://api.gateio.ws/api/v4/spot/candlesticks"
        f"?currency_pair={c}_{QUOTE}&interval=1m&limit={LIMIT}"
    )
    # [zaman_sn, hacim, kapanış, yüksek, düşük, açılış, ...]
    return [(int(k[0]) * 1000, float(k[5]), float(k[2])) for k in d]


def src_mexc(c):
    d = http_json(
        "https://api.mexc.com/api/v3/klines"
        f"?symbol={c}{QUOTE}&interval=1m&limit={LIMIT}"
    )
    return [(int(k[0]), float(k[1]), float(k[4])) for k in d]


def src_kucoin(c):
    start = int(time.time()) - LIMIT * 60
    d = http_json(
        "https://api.kucoin.com/api/v1/market/candles"
        f"?type=1min&symbol={c}-{QUOTE}&startAt={start}"
    )
    if d.get("code") != "200000":
        raise ValueError(d.get("msg"))
    # [zaman_sn, açılış, kapanış, yüksek, düşük, ...]
    return [(int(k[0]) * 1000, float(k[1]), float(k[2])) for k in d["data"]]


SOURCES = {
    "Binance": src_binance,
    "OKX": src_okx,
    "Bybit": src_bybit,
    "Gate": src_gate,
    "MEXC": src_mexc,
    "KuCoin": src_kucoin,
}


def fetch(coin, state):
    """Coini bulan ilk borsadan mumları getirir. Bir önceki çalışmada
    bulunan borsa önce denenir."""
    preferred = state["exchange"].get(coin)
    order = ([preferred] if preferred in SOURCES else []) + [
        n for n in SOURCES if n != preferred
    ]
    now_ms = time.time() * 1000
    for name in order:
        try:
            rows = SOURCES[name](coin)
        except Exception as e:  # bulunamadı, erişim engeli vb.
            print(f"  {coin} @ {name}: {type(e).__name__} {e}")
            continue
        rows = sorted(r for r in rows if r[1] > 0 and r[2] > 0)
        if len(rows) < 2 or rows[-1][0] < now_ms - 30 * 60_000:
            print(f"  {coin} @ {name}: veri yok/eski")
            continue
        state["exchange"][coin] = name
        return name, rows
    return None, None


def calc_change(rows):
    """Son fiyatın WINDOW dakika önceki fiyata göre yüzde değişimi."""
    last_ts, _, last_price = rows[-1]
    target = last_ts - WINDOW * 60_000
    before = [r for r in rows if r[0] <= target]
    ref = before[-1][2] if before else rows[0][1]
    return (last_price - ref) / ref * 100, ref, last_price


# -------------------------------------------------------------------- telegram
def send_telegram(text):
    if not TOKEN or not CHAT_ID:
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID tanımlı değil. Mesaj:\n" + text)
        return False
    data = urllib.parse.urlencode(
        {"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": "true"}
    ).encode()
    try:
        http_json(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=data)
        return True
    except urllib.error.HTTPError as e:
        print("Telegram hatası:", e.code, e.read().decode(errors="ignore"))
    except Exception as e:
        print("Telegram hatası:", e)
    return False


# ---------------------------------------------------------------------- durum
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("alerts", {})
    s.setdefault("exchange", {})
    return s


def save_state(s):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f)


def load_coins():
    coins = []
    with open(COINS_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.split("#")[0].replace(",", " ")
            coins += [w.strip().upper() for w in line.split() if w.strip()]
    return list(dict.fromkeys(coins))


# ----------------------------------------------------------------------- ana
def main():
    coins = load_coins()
    state = load_state()
    now = time.time()
    results, alerts, missing = [], [], []

    print(f"{len(coins)} coin kontrol ediliyor (eşik %{THRESHOLD:g}, {WINDOW} dk)")
    for coin in coins:
        ex, rows = fetch(coin, state)
        if not rows:
            missing.append(coin)
            continue
        pct, ref, price = calc_change(rows)
        results.append((coin, ex, pct, ref, price))
        print(f"  {coin:<10} {pct:+7.2f}%  {fmt_price(ref)} -> {fmt_price(price)}  ({ex})")

        if pct >= THRESHOLD:
            last = state["alerts"].get(coin, 0)
            if now - last >= COOLDOWN * 60:
                alerts.append((coin, ex, pct, ref, price))
                state["alerts"][coin] = now
            else:
                print(f"    bekleme süresinde, tekrar bildirilmedi")

    ok = True
    if alerts:
        alerts.sort(key=lambda a: -a[2])
        lines = [f"🚀 Son {WINDOW} dk'da %{THRESHOLD:g}+ yükselenler", ""]
        for coin, ex, pct, ref, price in alerts:
            lines.append(f"{coin}  +{pct:.1f}%")
            lines.append(f"{fmt_price(ref)} → {fmt_price(price)} · {ex}")
            lines.append("")
        ok = send_telegram("\n".join(lines).strip())

    if TEST_MODE:
        lines = [
            "✅ Coin alarm çalışıyor",
            f"Eşik: %{THRESHOLD:g} / {WINDOW} dk · tekrar bildirim arası {COOLDOWN} dk",
            "",
        ]
        for coin, ex, pct, ref, price in results:
            lines.append(f"{coin}: {pct:+.2f}% · {fmt_price(price)} ({ex})")
        for coin in missing:
            lines.append(f"{coin}: hiçbir borsada bulunamadı ❌")
        ok = send_telegram("\n".join(lines)) and ok

    save_state(state)

    if missing:
        print("Bulunamayan coinler:", ", ".join(missing))
    if not TOKEN or not CHAT_ID:
        print("HATA: Telegram secret'ları eksik.")
        sys.exit(1)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
