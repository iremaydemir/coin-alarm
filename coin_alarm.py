#!/usr/bin/env python3
"""
Coin Alarm
coins.txt içindeki coinlerin son WINDOW_MIN dakikadaki değişimine bakar,
THRESHOLD_PCT yüzdesinden fazla yükselenleri Telegram'a bildirir.
Alarm gelen coin için 15 dakikalık mumlardan hacim, RSI, trend ve ATR
hesaplanır; kural bazlı AL / BEKLE / SAT sinyali ve fiyat seviyeleri eklenir.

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

# ---- Sinyal kuralları (istersen buradan değiştir) ----
AN_INTERVAL = 15       # analiz mum süresi (dk)
AN_CANDLES = 100       # analizde kullanılan mum sayısı (15 dk x 100 = 25 saat)
VOL_STRONG = 3.0       # son 15 dk hacmi normalin en az bu katıysa "güçlü hacim"
VOL_WEAK = 1.5         # bunun altı "zayıf hacim"
RSI_MIN = 55           # AL için RSI alt sınır
RSI_MAX = 85           # AL için RSI üst sınır
RSI_OVERBOUGHT = 90    # bunun üstü aşırı alım -> SAT
STOP_ATR = 1.5         # stop mesafesi = ATR x bu
T1_R, T2_R = 1.5, 3.0  # hedefler: risk mesafesinin katı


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
# Her fonksiyon [(zaman_ms, açılış, yüksek, düşük, kapanış, hacim), ...] döndürür.
def src_binance(c, iv, n):
    d = http_json(
        "https://data-api.binance.vision/api/v3/klines"
        f"?symbol={c}{QUOTE}&interval={iv}m&limit={n}"
    )
    return [(int(k[0]), *map(float, k[1:6])) for k in d]


def src_okx(c, iv, n):
    d = http_json(
        "https://www.okx.com/api/v5/market/candles"
        f"?instId={c}-{QUOTE}&bar={iv}m&limit={min(n, 300)}"
    )
    if d.get("code") != "0":
        raise ValueError(d.get("msg"))
    return [(int(k[0]), *map(float, k[1:6])) for k in d["data"]]


def src_bybit(c, iv, n):
    d = http_json(
        "https://api.bybit.com/v5/market/kline"
        f"?category=spot&symbol={c}{QUOTE}&interval={iv}&limit={n}"
    )
    if d.get("retCode") != 0:
        raise ValueError(d.get("retMsg"))
    return [(int(k[0]), *map(float, k[1:6])) for k in d["result"]["list"]]


def src_gate(c, iv, n):
    d = http_json(
        "https://api.gateio.ws/api/v4/spot/candlesticks"
        f"?currency_pair={c}_{QUOTE}&interval={iv}m&limit={n}"
    )
    # [zaman_sn, hacim(quote), kapanış, yüksek, düşük, açılış, ...]
    return [
        (int(k[0]) * 1000, float(k[5]), float(k[3]), float(k[4]), float(k[2]), float(k[1]))
        for k in d
    ]


def src_mexc(c, iv, n):
    d = http_json(
        "https://api.mexc.com/api/v3/klines"
        f"?symbol={c}{QUOTE}&interval={iv}m&limit={n}"
    )
    return [(int(k[0]), *map(float, k[1:6])) for k in d]


def src_kucoin(c, iv, n):
    start = int(time.time()) - n * iv * 60
    d = http_json(
        "https://api.kucoin.com/api/v1/market/candles"
        f"?type={iv}min&symbol={c}-{QUOTE}&startAt={start}"
    )
    if d.get("code") != "200000":
        raise ValueError(d.get("msg"))
    # [zaman_sn, açılış, kapanış, yüksek, düşük, hacim, ...]
    return [
        (int(k[0]) * 1000, float(k[1]), float(k[3]), float(k[4]), float(k[2]), float(k[5]))
        for k in d["data"]
    ]


SOURCES = {
    "Binance": src_binance,
    "OKX": src_okx,
    "Bybit": src_bybit,
    "Gate": src_gate,
    "MEXC": src_mexc,
    "KuCoin": src_kucoin,
}


def clean(rows):
    return sorted(r for r in rows if r[1] > 0 and r[4] > 0)


def fetch(coin, state):
    """Coini bulan ilk borsadan 1 dk mumları getirir. Bir önceki çalışmada
    bulunan borsa önce denenir."""
    preferred = state["exchange"].get(coin)
    order = ([preferred] if preferred in SOURCES else []) + [
        n for n in SOURCES if n != preferred
    ]
    now_ms = time.time() * 1000
    for name in order:
        try:
            rows = clean(SOURCES[name](coin, 1, LIMIT))
        except Exception as e:  # bulunamadı, erişim engeli vb.
            print(f"  {coin} @ {name}: {type(e).__name__} {e}")
            continue
        if len(rows) < 2 or rows[-1][0] < now_ms - 30 * 60_000:
            print(f"  {coin} @ {name}: veri yok/eski")
            continue
        state["exchange"][coin] = name
        return name, rows
    return None, None


def calc_change(rows):
    """Son fiyatın WINDOW dakika önceki fiyata göre yüzde değişimi."""
    last_ts, last_price = rows[-1][0], rows[-1][4]
    target = last_ts - WINDOW * 60_000
    before = [r for r in rows if r[0] <= target]
    ref = before[-1][4] if before else rows[0][1]
    return (last_price - ref) / ref * 100, ref, last_price


# ------------------------------------------------------------------ göstergeler
def ema(vals, n):
    k = 2 / (n + 1)
    e = vals[0]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
    return e


def rsi(closes, n=14):
    gains, losses = [], []
    for a, b in zip(closes, closes[1:]):
        d = b - a
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    if len(gains) < n:
        return None
    ag = sum(gains[:n]) / n
    al = sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag = (ag * (n - 1) + g) / n
        al = (al * (n - 1) + l) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


def atr(rows, n=14):
    trs = []
    for prev, cur in zip(rows, rows[1:]):
        h, l, pc = cur[2], cur[3], prev[4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < n:
        return None
    a = sum(trs[:n]) / n
    for t in trs[n:]:
        a = (a * (n - 1) + t) / n
    return a


def analyze(rows):
    """Analiz mumlarından sinyal ve seviyeler."""
    if len(rows) < 60:
        return None
    closes = [r[4] for r in rows]
    price = closes[-1]
    k = max(1, WINDOW // AN_INTERVAL)          # son 15 dk = 3 mum
    recent, prior = rows[-k:], rows[:-k]
    avg_vol = sum(r[5] for r in prior) / len(prior)
    vol_ratio = (sum(r[5] for r in recent) / k) / avg_vol if avg_vol > 0 else 0
    prior_high = max(r[2] for r in prior[-4 * 60 // AN_INTERVAL:])  # önceki 4 saatin tepesi
    e20, e50 = ema(closes, 20), ema(closes, 50)
    r = rsi(closes)
    a = atr(rows)
    if r is None or not a:
        return None

    checks = [
        ("hacim güçlü", vol_ratio >= VOL_STRONG),
        ("trend yukarı", price > e20 > e50),
        ("RSI sağlıklı", RSI_MIN <= r <= RSI_MAX),
        ("direnç kırıldı", price > prior_high),
    ]
    score = sum(ok for _, ok in checks)

    if r >= RSI_OVERBOUGHT or vol_ratio < VOL_WEAK:
        signal = "SAT"
        why = "aşırı alım" if r >= RSI_OVERBOUGHT else "hacim zayıf"
        entry = e20
        stop = e20 - STOP_ATR * a
        levels = {
            "Kâr al": price,
            "Tekrar alım bölgesi": entry,
            "Stop (alım yapılırsa)": stop,
        }
    elif score >= 3:
        signal, why = "AL", ", ".join(n for n, ok in checks if ok)
        stop = price - STOP_ATR * a
        risk = price - stop
        levels = {
            "Giriş": price,
            "Stop": stop,
            "Hedef 1": price + T1_R * risk,
            "Hedef 2": price + T2_R * risk,
        }
    else:
        signal = "BEKLE"
        why = "eksik: " + ", ".join(n for n, ok in checks if not ok)
        entry = e20
        stop = entry - STOP_ATR * a
        risk = entry - stop
        levels = {
            "Geri çekilmede alım": entry,
            "Stop": stop,
            "Hedef": entry + T2_R * risk,
        }
    levels = {k_: v for k_, v in levels.items() if v > 0}
    return {
        "signal": signal, "why": why, "score": score,
        "vol_ratio": vol_ratio, "rsi": r,
        "trend": "↑" if price > e20 > e50 else ("↓" if price < e20 < e50 else "→"),
        "levels": levels,
    }


def analyze_coin(ex, coin, price=None):
    try:
        rows = clean(SOURCES[ex](coin, AN_INTERVAL, AN_CANDLES))
        if rows and price:  # son mumu anlık fiyata eşitle
            t, o, h, l, _, v = rows[-1]
            rows[-1] = (t, o, max(h, price), min(l, price), price, v)
        return analyze(rows)
    except Exception as e:
        print(f"  {coin} analiz hatası: {type(e).__name__} {e}")
        return None


SIGNAL_ICON = {"AL": "🟢", "BEKLE": "🟡", "SAT": "🔴"}


def alert_text(coin, ex, pct, ref, price, an):
    lines = [f"🚀 {coin}  {pct:+.1f}% ({WINDOW} dk) · {ex}",
             f"Fiyat: {fmt_price(ref)} → {fmt_price(price)}"]
    if an:
        lines.append(
            f"Hacim: {an['vol_ratio']:.1f}x · RSI: {an['rsi']:.0f} · Trend: {an['trend']}"
        )
        lines.append(f"{SIGNAL_ICON[an['signal']]} {an['signal']} ({an['score']}/4 · {an['why']})")
        lines.append(" · ".join(f"{k}: {fmt_price(v)}" for k, v in an["levels"].items()))
    else:
        lines.append("Analiz için yeterli veri yok")
    return "\n".join(lines)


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
                print("    bekleme süresinde, tekrar bildirilmedi")

    ok = True
    if alerts:
        alerts.sort(key=lambda a: -a[2])
        blocks = [alert_text(*a, analyze_coin(a[1], a[0], a[4])) for a in alerts]
        blocks.append("ℹ️ Kural bazlı otomatik sinyal, yatırım tavsiyesi değildir.")
        ok = send_telegram("\n\n".join(blocks))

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

        # Analiz bölümünü denemek için en çok yükselen coinin örnek analizi
        if results:
            top = max(results, key=lambda r: r[2])
            sample = alert_text(*top, analyze_coin(top[1], top[0], top[4]))
            ok = send_telegram("🧪 Örnek analiz (eşik aranmadan)\n\n" + sample) and ok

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
