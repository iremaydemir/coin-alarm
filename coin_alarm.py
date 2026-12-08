#!/usr/bin/env python3
"""
Coin Alarm
coins.txt içindeki coinlerin son WINDOW_MIN dakikadaki değişimine bakar,
THRESHOLD_PCT yüzdesinden fazla yükselenleri Telegram'a bildirir.

- Her coin, 24 saatlik hacmi en yüksek olan borsadan takip edilir
  (Binance, OKX, Bybit, Bitget, Gate, MEXC, KuCoin; USDT paritesi).
  coins.txt'de "RAVE@BITGET" yazarak borsa elle de seçilebilir.
- Son WINDOW_MIN dakikadaki işlem hacmi MIN_VOL_USDT altındaysa alarm
  gönderilmez (az işlem gören piyasalardaki sahte sıçramaları eler).
- Alarm gelen coin için 15 dakikalık mumlardan hacim, RSI, trend ve ATR
  hesaplanır; kural bazlı AL / BEKLE / SAT sinyali ve fiyat seviyeleri eklenir.
- Teknik AL taraması: %10 yükselmemiş olsa bile 4 kontrolün dördünü de geçen
  (güçlü hacim, yukarı trend, sağlıklı RSI, direnç kırılımı) coinler ayrıca
  bildirilir. Aynı coin için BUY_COOLDOWN_MIN dakikada bir.
- Düşüş alarmı: WINDOW_MIN dakikada THRESHOLD_PCT'den fazla düşenler için
  tepki yükselişi analizi (aşırı satım, satış hacmi, dipten dönüş, 24s dip).

Ek paket gerektirmez, sadece Python standart kütüphanesi.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

THRESHOLD = float(os.environ.get("THRESHOLD_PCT", "10"))
WINDOW = int(os.environ.get("WINDOW_MIN", "15"))
COOLDOWN = int(os.environ.get("COOLDOWN_MIN", "60"))
MIN_VOL = float(os.environ.get("MIN_VOL_USDT", "10000"))
BUY_SCAN = os.environ.get("BUY_SCAN", "true").strip().lower() != "false"
DROP_SCAN = os.environ.get("DROP_SCAN", "true").strip().lower() != "false"
BUY_COOLDOWN = int(os.environ.get("BUY_COOLDOWN_MIN", "240"))
DIGEST_MIN = int(os.environ.get("DIGEST_MIN", "0"))    # "yakın olanlar" özeti aralığı dk (0 = kapalı)
DIGEST_MAX = 10                                         # özette en fazla kaç yakın coin
QUOTE = os.environ.get("QUOTE", "USDT").upper()
TEST_MODE = os.environ.get("TEST_MODE", "").strip().lower() == "true"
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

STATE_FILE = "state.json"
COINS_FILE = "coins.txt"
LIMIT = WINDOW + 5          # birkaç fazladan 1 dakikalık mum
REPICK_HOURS = 12           # borsa seçimi bu kadar saatte bir yenilenir
WORKERS = 16                # aynı anda yapılan sorgu sayısı

# ---- Sinyal kuralları (istersen buradan değiştir) ----
AN_INTERVAL = 15       # analiz mum süresi (dk)
AN_CANDLES = 100       # analizde kullanılan mum sayısı (15 dk x 100 = 25 saat)
VOL_STRONG = 3.0       # son 15 dk hacmi normalin en az bu katıysa "güçlü hacim"
VOL_WEAK = 1.5         # bunun altı "zayıf hacim"
RSI_MIN = 55           # AL için RSI alt sınır
RSI_MAX = 70           # AL için RSI üst sınır (üstü: geri çekilme beklenir)
RSI_OVERBOUGHT = 90    # bunun üstü aşırı alım -> SAT
STOP_ATR = 1.5         # stop mesafesi = ATR x bu
TYP_HOURS = 2          # hedef 1: coinin bu kadar saatte tipik (medyan) yükselişi
MIN_RR = 0.8           # hedef 1 kazancı en az riskin bu katı olmalı
T1_R, T2_R = 1.5, 3.0  # hedefler: risk mesafesinin katı
EXT_MAX = 2.0          # fiyat EMA20'den bu kadar ATR'den fazla uzaksa "aşırı uzamış"
WATCH_HOURS = 8        # kırılım sonrası geri çekilme bu kadar saat beklenir
PULLBACK_RSI = 65      # geri çekilme alımında RSI üst sınır
DROP_RSI = 30          # düşüşte "aşırı satım" sınırı
SLOW_DROP = 20.0       # son 3 saatin tepesinden bu kadar % düşen coin dönüş için izlenir
DROP_WATCH_HOURS = 6   # düşüş sonrası dönüş bu kadar saat beklenir
REBOUND_MIN = 3.0      # dipten en az bu kadar % yükselince "dönüş" sayılır
REBOUND_COOLDOWN = 240 # aynı coin için dipten dönüş mesajı arası (dk)
DROP_BOUNCE = 2.0      # dipten en az bu kadar % dönmüşse "toparlanma başladı"


# ---------------------------------------------------------------- yardımcılar
def http_json(url, data=None):
    req = urllib.request.Request(
        url, data=data, headers={"User-Agent": "Mozilla/5.0 (coin-alarm)"}
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def fmt_price(p):
    return f"{p:.6g}"


TRY_RATE = None  # 1 USDT kaç TL; main() içinde doldurulur


def fmt_try(v):
    """Türk biçimi: ₺1.234 / ₺21,37 / ₺0,01073"""
    if v >= 1000:
        s_ = f"{v:,.0f}".replace(",", ".")
    elif v >= 1:
        s_ = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    else:
        s_ = f"{v:.4g}".replace(".", ",")
    return "₺" + s_


def px(v):
    """Fiyatı USD ve (varsa) TL olarak yazar."""
    if TRY_RATE:
        return f"${fmt_price(v)} ({fmt_try(v * TRY_RATE)})"
    return fmt_price(v)


def get_try_rate():
    for url, key in [
        ("https://data-api.binance.vision/api/v3/ticker/price?symbol=USDTTRY", "price"),
        ("https://open.er-api.com/v6/latest/USD", "TRY"),
    ]:
        try:
            d = http_json(url)
            v = float(d["rates"]["TRY"] if key == "TRY" else d[key])
            if v > 0:
                return v
        except Exception as e:
            print("TL kuru alınamadı:", url, e)
    return None


def fmt_usd(v):
    if v >= 1e6:
        return f"${v / 1e6:.1f}M"
    if v >= 1e3:
        return f"${v / 1e3:.0f}K"
    return f"${v:.0f}"


# ------------------------------------------------------------- borsa kaynakları
# Mum fonksiyonları [(zaman_ms, açılış, yüksek, düşük, kapanış, hacim_USDT), ...]
# Hacim fonksiyonları 24 saatlik USDT hacmini döndürür.
def binance_c(c, iv, n):
    d = http_json("https://data-api.binance.vision/api/v3/klines"
                  f"?symbol={c}{QUOTE}&interval={iv}m&limit={n}")
    return [(int(k[0]), *map(float, k[1:5]), float(k[7])) for k in d]


def binance_v(c):
    d = http_json(f"https://data-api.binance.vision/api/v3/ticker/24hr?symbol={c}{QUOTE}")
    return float(d["quoteVolume"])


def okx_c(c, iv, n):
    d = http_json("https://www.okx.com/api/v5/market/candles"
                  f"?instId={c}-{QUOTE}&bar={iv}m&limit={min(n, 300)}")
    if d.get("code") != "0":
        raise ValueError(d.get("msg"))
    return [(int(k[0]), *map(float, k[1:5]), float(k[7])) for k in d["data"]]


def okx_v(c):
    d = http_json(f"https://www.okx.com/api/v5/market/ticker?instId={c}-{QUOTE}")
    if d.get("code") != "0" or not d.get("data"):
        raise ValueError(d.get("msg"))
    return float(d["data"][0]["volCcy24h"])


def bybit_c(c, iv, n):
    d = http_json("https://api.bybit.com/v5/market/kline"
                  f"?category=spot&symbol={c}{QUOTE}&interval={iv}&limit={n}")
    if d.get("retCode") != 0:
        raise ValueError(d.get("retMsg"))
    return [(int(k[0]), *map(float, k[1:5]), float(k[6])) for k in d["result"]["list"]]


def bybit_v(c):
    d = http_json(f"https://api.bybit.com/v5/market/tickers?category=spot&symbol={c}{QUOTE}")
    if d.get("retCode") != 0 or not d["result"]["list"]:
        raise ValueError(d.get("retMsg"))
    return float(d["result"]["list"][0]["turnover24h"])


def bitget_c(c, iv, n):
    d = http_json("https://api.bitget.com/api/v2/spot/market/candles"
                  f"?symbol={c}{QUOTE}&granularity={iv}min&limit={n}")
    if d.get("code") != "00000":
        raise ValueError(d.get("msg"))
    return [(int(k[0]), *map(float, k[1:5]), float(k[7])) for k in d["data"]]


def bitget_v(c):
    d = http_json(f"https://api.bitget.com/api/v2/spot/market/tickers?symbol={c}{QUOTE}")
    if d.get("code") != "00000" or not d.get("data"):
        raise ValueError(d.get("msg"))
    t = d["data"][0]
    return float(t.get("usdtVolume") or t.get("quoteVolume") or 0)


def gate_c(c, iv, n):
    d = http_json("https://api.gateio.ws/api/v4/spot/candlesticks"
                  f"?currency_pair={c}_{QUOTE}&interval={iv}m&limit={n}")
    # [zaman_sn, hacim(USDT), kapanış, yüksek, düşük, açılış, ...]
    return [(int(k[0]) * 1000, float(k[5]), float(k[3]), float(k[4]), float(k[2]), float(k[1]))
            for k in d]


def gate_v(c):
    d = http_json(f"https://api.gateio.ws/api/v4/spot/tickers?currency_pair={c}_{QUOTE}")
    return float(d[0]["quote_volume"])


def mexc_c(c, iv, n):
    d = http_json("https://api.mexc.com/api/v3/klines"
                  f"?symbol={c}{QUOTE}&interval={iv}m&limit={n}")
    return [(int(k[0]), *map(float, k[1:5]), float(k[7])) for k in d]


def mexc_v(c):
    d = http_json(f"https://api.mexc.com/api/v3/ticker/24hr?symbol={c}{QUOTE}")
    return float(d["quoteVolume"])


def kucoin_c(c, iv, n):
    start = int(time.time()) - n * iv * 60
    d = http_json("https://api.kucoin.com/api/v1/market/candles"
                  f"?type={iv}min&symbol={c}-{QUOTE}&startAt={start}")
    if d.get("code") != "200000":
        raise ValueError(d.get("msg"))
    # [zaman_sn, açılış, kapanış, yüksek, düşük, hacim, hacim_USDT]
    return [(int(k[0]) * 1000, float(k[1]), float(k[3]), float(k[4]), float(k[2]), float(k[6]))
            for k in d["data"]]


def kucoin_v(c):
    d = http_json(f"https://api.kucoin.com/api/v1/market/stats?symbol={c}-{QUOTE}")
    if d.get("code") != "200000":
        raise ValueError(d.get("msg"))
    return float(d["data"]["volValue"] or 0)


SOURCES = {
    "Binance": (binance_c, binance_v),
    "OKX": (okx_c, okx_v),
    "Bybit": (bybit_c, bybit_v),
    "Bitget": (bitget_c, bitget_v),
    "Gate": (gate_c, gate_v),
    "MEXC": (mexc_c, mexc_v),
    "KuCoin": (kucoin_c, kucoin_v),
}
SOURCE_BY_UPPER = {n.upper(): n for n in SOURCES}


def candles(ex, coin, iv, n):
    rows = SOURCES[ex][0](coin, iv, n)
    return sorted(r for r in rows if r[1] > 0 and r[4] > 0)


def vol24(ex, coin):
    try:
        return SOURCES[ex][1](coin)
    except Exception:
        return 0.0


def pick_exchange(coin):
    """24 saatlik USDT hacmi en yüksek borsayı bulur."""
    vols = {ex: vol24(ex, coin) for ex in SOURCES}
    ex = max(vols, key=vols.get)
    return (ex, vols[ex]) if vols[ex] > 0 else (None, 0.0)


# ------------------------------------------------------------------ tek coin
def check_coin(item, cache):
    """item = (coin, zorunlu_borsa|None). Sonuç sözlüğü döndürür."""
    coin, forced = item
    now = time.time()
    c = cache.get(coin)
    if forced:
        ex, v24 = forced, vol24(forced, coin)
    elif isinstance(c, dict) and now - c.get("ts", 0) < REPICK_HOURS * 3600:
        ex, v24 = c["ex"], c.get("vol24", 0.0)
    else:
        ex, v24 = pick_exchange(coin)
    if not ex:
        return {"coin": coin, "missing": True}

    rows = None
    try:
        rows = candles(ex, coin, 1, LIMIT)
    except Exception as e:
        print(f"  {coin} @ {ex}: {type(e).__name__} {e}")
    if (not rows or rows[-1][0] < now * 1000 - 30 * 60_000) and not forced:
        ex, v24 = pick_exchange(coin)          # borsa değişmiş olabilir
        rows = candles(ex, coin, 1, LIMIT) if ex else None
    if not rows or len(rows) < 2:
        return {"coin": coin, "missing": True}

    last_ts, price = rows[-1][0], rows[-1][4]
    target = last_ts - WINDOW * 60_000
    before = [r for r in rows if r[0] <= target]
    ref = before[-1][4] if before else rows[0][1]
    pct = (price - ref) / ref * 100
    win = [r for r in rows if r[0] > target] or rows[-1:]
    vol_win = sum(r[5] for r in win)
    low_win = min(min(r[3] for r in win), price)
    return {"coin": coin, "ex": ex, "vol24": v24, "pct": pct, "ref": ref,
            "price": price, "vol_win": vol_win, "low_win": low_win, "missing": False}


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


def typical_rise(rows, hours=TYP_HOURS):
    """Coinin kendi geçmişinde, herhangi bir mumdan sonraki `hours` saat içinde
    görülen en yüksek fiyata kadar yükselişin medyanı (oran, ör. 0.025 = %2,5)."""
    h = max(1, hours * 60 // AN_INTERVAL)
    vals = []
    for i in range(len(rows) - h - 1):
        c = rows[i][4]
        top = max(r[2] for r in rows[i + 1:i + 1 + h])
        vals.append(max(0.0, (top - c) / c))
    if not vals:
        return 0.02
    vals.sort()
    return max(vals[len(vals) // 2], 0.005)


def cap_t1(entry, structural, typ):
    """Hedef 1 = yapısal hedef ile coinin tipik hareketinden küçük olanı."""
    return min(structural, entry * (1 + typ))


def analyze(rows, vol_win):
    """Analiz mumlarından sinyal ve seviyeler.
    vol_win: son WINDOW dakikanın (1 dk mumlardan) gerçek hacmi."""
    if len(rows) < 60:
        return None
    closes = [r[4] for r in rows]
    price = closes[-1]
    done = rows[:-2]                            # tamamlanmış, pencereden önceki mumlar
    avg_vol = sum(r[5] for r in done[-48:]) / len(done[-48:])
    vol_ratio = (vol_win * AN_INTERVAL / WINDOW) / avg_vol if avg_vol > 0 else 0
    prior_high = max(r[2] for r in done[-4 * 60 // AN_INTERVAL:])  # önceki 4 saatin tepesi
    e20, e50 = ema(closes, 20), ema(closes, 50)
    r = rsi(closes)
    a = atr(rows)
    if r is None or not a:
        return None

    ext = (price - e20) / a                     # EMA20'ye uzaklık (ATR cinsinden)
    breakout = (vol_ratio >= VOL_STRONG and price > e20 > e50 and price > prior_high
                and r >= RSI_MIN)
    extended = ext > EXT_MAX or r > RSI_MAX
    checks = [
        ("hacim güçlü", vol_ratio >= VOL_STRONG),
        ("trend yukarı", price > e20 > e50),
        ("RSI sağlıklı", RSI_MIN <= r <= RSI_MAX),
        ("direnç kırıldı", price > prior_high),
    ]
    score = sum(ok for _, ok in checks)
    base = max(x[2] for x in rows[-26:-8])     # yükselişten önceki bölgenin tepesi (2-6 saat önce)
    typ = typical_rise(rows[:-1])
    extra = {"price": price, "e20": e20, "atr": a, "level": max(base, e20), "ext": ext,
             "low_recent": min(x[3] for x in rows[-2:]), "breakout": breakout,
             "prev_close": rows[-2][4], "high_3h": max(x[2] for x in rows[-12:]),
             "prior_high": prior_high, "e50": e50, "checks": checks, "typ": typ,
             "extended": extended}

    if breakout and extended:
        # Kırılım var ama fiyat ortalamadan çok uzak: tepeden alma, geri çekilme bekle
        zone = max(base, e20)
        signal = "BEKLE"
        why = f"aşırı uzamış (EMA20'nin {ext:.1f} ATR üstü), geri çekilme bekle"
        levels = {
            "Alım bölgesi": zone,
            "Stop (alım yapılırsa)": zone - a,
            "Hedef": price,
        }
    elif r >= RSI_OVERBOUGHT or vol_ratio < VOL_WEAK:
        signal = "SAT"
        why = "aşırı alım" if r >= RSI_OVERBOUGHT else "hacim zayıf"
        levels = {
            "Kâr al": price,
            "Tekrar alım bölgesi": e20,
            "Stop (alım yapılırsa)": e20 - STOP_ATR * a,
        }
    elif score >= 3 and not extended:
        signal, why = "AL", ", ".join(n for n, ok in checks if ok)
        stop = min(price - STOP_ATR * a, min(prior_high, e20) - a)  # kırılım seviyesinin altı
        risk = price - stop
        levels = {
            "Giriş": price,
            "Stop": stop,
            "Hedef 1": cap_t1(price, price + T1_R * risk, typ),
            "Hedef 2": max(cap_t1(price, price + T2_R * risk, 2 * typ),
                           cap_t1(price, price + T1_R * risk, typ) * 1.005),
        }
    else:
        signal = "BEKLE"
        why = "eksik: " + ", ".join(n for n, ok in checks if not ok)
        stop = e20 - STOP_ATR * a
        levels = {
            "Geri çekilmede alım": e20,
            "Stop": stop,
            "Hedef": cap_t1(e20, e20 + T2_R * (e20 - stop), typ),
        }
    levels = {k_: v for k_, v in levels.items() if v > 0}
    return {
        "signal": signal, "why": why, "score": score,
        "vol_ratio": vol_ratio, "rsi": r,
        "trend": "↑" if price > e20 > e50 else ("↓" if price < e20 < e50 else "→"),
        "levels": levels, **extra,
    }


def check_watch(w, an, now):
    """İzlenen kırılım için: ('al', analiz) / ('iptal', neden) / ('sürüyor', None)."""
    a, level, price = an["atr"], w["level"], an["price"]
    w["peak"] = max(w["peak"], price)
    if now - w["ts"] > WATCH_HOURS * 3600:
        return "iptal", "süre doldu"
    if price < level - a:
        return "iptal", "kırılım başarısız (seviyenin altına düştü)"
    touched = an["low_recent"] <= level + 0.5 * a
    bounced = price >= level and price >= an["low_recent"] + 0.3 * a
    if touched and bounced and an["rsi"] <= PULLBACK_RSI:
        stop = min(an["low_recent"], level) - 0.5 * a
        risk = price - stop
        t1 = cap_t1(price, w["peak"], an["typ"])
        t2 = w["peak"]
        if risk <= 0 or t1 - price < MIN_RR * risk:  # kazanç/risk yetersiz
            return "sürüyor", None
        sig = dict(an)
        sig.update(signal="AL", score=4,
                   why=f"kırılım seviyesine ({fmt_price(level)}) geri çekildi ve döndü",
                   levels={"Giriş": price, "Stop": stop,
                           "Hedef 1": t1, "Hedef 2 (önceki zirve)": t2})
        return "al", sig
    return "sürüyor", None


def check_drop_watch(w, an, now):
    """Sert düşüş sonrası dipten dönüş: ('al', analiz) / ('iptal', neden) / ('sürüyor', None)."""
    a, price = an["atr"], an["price"]
    new_low = min(an["low_recent"], price)
    if new_low < w["low"]:
        w["low"], w["ts_low"] = new_low, now
    w["rsi_min"] = min(w.get("rsi_min", 100), an["rsi"])
    low, ref = w["low"], w["ref"]
    if now - w["ts"] > DROP_WATCH_HOURS * 3600:
        return "iptal", "süre doldu"
    t1 = low + (ref - low) * 0.5               # düşüşün yarısını geri alma
    if price >= t1:
        return "iptal", "dönüş çok hızlı oldu, hedefe zaten yaklaştı"
    bounce = (price - low) / low * 100
    held = now - w["ts_low"] >= 10 * 60        # dip en az 10 dakikadır kırılmadı
    green = price > an["prev_close"]           # son 15 dk mumu yükselişte
    rsi_ok = w["rsi_min"] + 8 <= an["rsi"] <= 60   # RSI dipten yükselmeye başladı, henüz ısınmadı
    if bounce >= REBOUND_MIN and price >= low + a and held and green and rsi_ok:
        stop = low - 0.5 * a
        risk = price - stop
        h1 = cap_t1(price, t1, an["typ"])
        if risk <= 0 or h1 - price < MIN_RR * risk:  # kazanç/risk yetersiz
            return "sürüyor", None
        sig = dict(an)
        sig.update(signal="TEPKİ AL", score=4,
                   why=f"dipten %{bounce:.1f} döndü, dip {int((now - w['ts_low']) // 60)} dk'dır korunuyor",
                   levels={"Giriş": price, "Stop (dibin altı)": stop,
                           "Hedef 1": h1, "Hedef 2 (yarı dönüş)": t1})
        return "al", sig
    return "sürüyor", None


def missing_detail(name, an):
    """Eksik şartın ne kadar eksik olduğunu kısa yazı olarak verir."""
    p = an["price"]
    if name == "hacim güçlü":
        return f"hacim {an['vol_ratio']:.1f}x/{VOL_STRONG:g}x"
    if name == "trend yukarı":
        return "trend yukarı değil"
    if name == "RSI sağlıklı":
        return f"RSI {an['rsi']:.0f} ({RSI_MIN}-{RSI_MAX} olmalı)"
    if name == "direnç kırıldı":
        return f"dirence %{(an['prior_high'] - p) / p * 100:.1f} var ({fmt_price(an['prior_high'])})"
    return name


def plan_near(an, miss):
    """3/4 coin için (al_koşulu, giriş, stop, hedef1, hedef2)."""
    a, p = an["atr"], an["price"]
    if miss == "hacim güçlü":
        entry = p
        cond = "hacimle onaylanırsa ~"
        stop = min(p - STOP_ATR * a, an["e20"] - a)
    else:                                   # direnç / RSI / trend eksik: kırılımı bekle
        entry = max(p, an["prior_high"])
        cond = "üstüne çıkarsa "
        stop = entry - STOP_ATR * a
    risk = entry - stop
    typ = an["typ"]
    t1 = cap_t1(entry, entry + T1_R * risk, typ)
    t2 = max(cap_t1(entry, entry + T2_R * risk, 2 * typ), t1 * 1.005)
    return cond, entry, stop, t1, t2


def build_digest(an_map, watch, dwatch, skip):
    """Yakın olanlar özeti. Boşsa None; değilse metni üreten fonksiyon döndürür."""
    near = []
    for coin, (r, an) in an_map.items():
        if coin in skip or coin in watch or coin in dwatch:
            continue
        if an["score"] == 3 and not an["extended"]:
            miss = [n for n, ok in an["checks"] if not ok][0]
            near.append((coin, r, an, miss))
    near.sort(key=lambda x: -x[2]["vol_ratio"])
    near = near[:DIGEST_MAX]
    w_items = [(c, w, an_map[c][1]) for c, w in watch.items() if c in an_map and c not in skip]
    d_items = [(c, w, an_map[c][1]) for c, w in dwatch.items() if c in an_map and c not in skip]
    if not (near or w_items or d_items):
        return None

    def text():
        lines = ["🔎 Yakın olanlar (son 15 dk)"]
        if near:
            lines.append("")
            lines.append("3/4 şart sağlanıyor, eksik olan:")
            for coin, r, an, miss in near:
                cond, entry, stop, t1, t2 = plan_near(an, miss)
                lines.append(f"• {coin} {px(an['price'])} · {missing_detail(miss, an)}")
                if cond.startswith("hacim"):
                    lines.append(f"   Al: {cond}{px(entry)}")
                else:
                    lines.append(f"   Al: {px(entry)} {cond.strip()}")
                lines.append(f"   Stop: {px(stop)} · Sat: {px(t1)} / {px(t2)}")
        if w_items:
            lines.append("")
            lines.append("↩️ Geri çekilme bekleniyor:")
            for coin, w, an in w_items:
                a = an["atr"]
                d = (an["price"] - w["level"]) / w["level"] * 100
                top = w["level"] + 0.5 * a
                lines.append(f"• {coin} {px(an['price'])} · bölgeye %{d:.1f} var")
                lines.append(f"   Al: {px(w['level'])} – {px(top)} arasına düşüp dönerse")
                lines.append(f"   Stop: {px(w['level'] - a)} · Sat: "
                             f"{px(cap_t1(top, w['peak'], an['typ']))} / {px(w['peak'])}")
        if d_items:
            lines.append("")
            lines.append("📉 Dipten dönüş bekleniyor:")
            for coin, w, an in d_items:
                a, low = an["atr"], w["low"]
                b = (an["price"] - low) / low * 100
                trig = max(low * (1 + REBOUND_MIN / 100), low + a)
                lines.append(f"• {coin} {px(an['price'])} · dip {px(low)} (dipten %{b:.1f})")
                lines.append(f"   Al: {px(trig)} üstüne çıkar ve dip korunursa")
                half = low + (w['ref'] - low) * 0.5
                lines.append(f"   Stop: {px(low - 0.5 * a)} · Sat: "
                             f"{px(cap_t1(trig, half, an['typ']))} / {px(half)}")
        lines.append("")
        lines.append(f"Sat: 1. hedef (coinin {TYP_HOURS} saatlik tipik hareketi) / 2. hedef · "
                     "Stop: bu fiyatın altına düşerse çık")
        lines.append("ℹ️ Bilgi amaçlı; kesin sinyal değildir.")
        return "\n".join(lines)
    return text


def analyze_drop(rows, res):
    """Sert düşüş sonrası tepki yükselişi ihtimali."""
    if len(rows) < 60:
        return None
    closes = [r[4] for r in rows]
    price, ref, low = closes[-1], res["ref"], res["low_win"]
    done = rows[:-2]
    avg_vol = sum(r[5] for r in done[-48:]) / len(done[-48:])
    vol_ratio = (res["vol_win"] * AN_INTERVAL / WINDOW) / avg_vol if avg_vol > 0 else 0
    low24 = min(r[3] for r in done[-24 * 60 // AN_INTERVAL:])   # düşüşten önceki 24s dip
    e20, e50 = ema(closes, 20), ema(closes, 50)
    r = rsi(closes)
    a = atr(rows)
    if r is None or not a:
        return None
    typ = typical_rise(rows[:-1])
    bounce = (price - low) / low * 100 if low > 0 else 0

    checks = [
        ("aşırı satım", r <= DROP_RSI),
        ("satış hacmi yüksek", vol_ratio >= VOL_STRONG),
        (f"dipten %{bounce:.1f} döndü", bounce >= DROP_BOUNCE),
        ("24s dip korundu", low >= low24),
    ]
    score = sum(ok for _, ok in checks)
    stop = low - 0.5 * a
    half = price + (ref - price) * 0.5          # düşüşün yarısını geri alma
    if score >= 3:
        signal, why = "TEPKİ AL", ", ".join(n for n, ok in checks if ok)
        levels = {"Giriş": price, "Stop": stop,
                  "Hedef 1": cap_t1(price, half, typ), "Hedef 2 (yarı dönüş)": half}
    elif score == 2:
        signal = "BEKLE"
        why = "eksik: " + ", ".join(n for n, ok in checks if not ok)
        confirm = max(price, low * (1 + DROP_BOUNCE / 100)) + 0.5 * a
        levels = {"Onay (üstüne çıkarsa al)": confirm, "Stop": stop,
                  "Hedef": cap_t1(confirm, half, typ)}
    else:
        signal = "UZAK DUR"
        why = "düşüş devam edebilir; eksik: " + ", ".join(n for n, ok in checks if not ok)
        levels = {"Dip (15 dk)": low}
        if low24 < low:
            levels["Sonraki destek (24s dip)"] = low24
    levels = {k_: v for k_, v in levels.items() if v > 0}
    return {
        "signal": signal, "why": why, "score": score,
        "vol_ratio": vol_ratio, "rsi": r,
        "trend": "↑" if price > e20 > e50 else ("↓" if price < e20 < e50 else "→"),
        "levels": levels, "typ": typ,
    }


def analyze_coin(res, mode="up"):
    try:
        rows = candles(res["ex"], res["coin"], AN_INTERVAL, AN_CANDLES)
        if rows:  # son mumu anlık fiyata eşitle
            t, o, h, l, _, v = rows[-1]
            p = res["price"]
            rows[-1] = (t, o, max(h, p), min(l, p), p, v)
        if mode == "down":
            return analyze_drop(rows, res)
        return analyze(rows, res["vol_win"])
    except Exception as e:
        print(f"  {res['coin']} analiz hatası: {type(e).__name__} {e}")
        return None


SIGNAL_ICON = {"AL": "🟢", "BEKLE": "🟡", "SAT": "🔴", "TEPKİ AL": "🟢", "UZAK DUR": "🔴"}


def alert_text(res, an, head="🚀"):
    lines = [f"{head} {res['coin']}  {res['pct']:+.1f}% ({WINDOW} dk) · {res['ex']}",
             f"Fiyat: {px(res['ref'])} → {px(res['price'])}",
             f"İşlem hacmi: son {WINDOW} dk {fmt_usd(res['vol_win'])} · 24s {fmt_usd(res['vol24'])}"]
    if an:
        lines.append(
            f"Hacim: {an['vol_ratio']:.1f}x · RSI: {an['rsi']:.0f} · Trend: {an['trend']}"
        )
        if an.get("typ"):
            lines.append(f"Tipik {TYP_HOURS} saatlik yükselişi: %{an['typ'] * 100:.1f} (hedef 1 buna göre)")
        lines.append(f"{SIGNAL_ICON[an['signal']]} {an['signal']} ({an['score']}/4 · {an['why']})")
        lines += [f"{k}: {px(v)}" for k, v in an["levels"].items()]
    else:
        lines.append("Analiz için yeterli veri yok")
    return "\n".join(lines)


# -------------------------------------------------------------------- telegram
def send_telegram(text):
    if not TOKEN or not CHAT_ID:
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID tanımlı değil. Mesaj:\n" + text)
        return False
    # Telegram 4096 karakter sınırı: gerekirse parçala
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3800:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    ok = True
    for chunk in chunks:
        data = urllib.parse.urlencode(
            {"chat_id": CHAT_ID, "text": chunk.strip(), "disable_web_page_preview": "true"}
        ).encode()
        sent = False
        for attempt in range(1, 5):            # en fazla 4 deneme
            wait = 3 * attempt
            try:
                http_json(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=data)
                sent = True
                break
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="ignore")
                print(f"Telegram hatası (deneme {attempt}):", e.code, body)
                if e.code == 429:
                    try:
                        wait = int(json.loads(body)["parameters"]["retry_after"]) + 1
                    except Exception:
                        pass
                elif 400 <= e.code < 500:
                    break                      # tekrar denemek işe yaramaz
            except Exception as e:
                print(f"Telegram hatası (deneme {attempt}):", e)
            time.sleep(wait)
        ok = ok and sent
    return ok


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
    """'RAVE' ya da 'RAVE@BITGET' biçimini okur -> [(coin, borsa|None)]"""
    items = {}
    with open(COINS_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.split("#")[0].replace(",", " ")
            for w in line.split():
                w = w.strip().upper()
                if not w:
                    continue
                coin, _, ex = w.partition("@")
                forced = SOURCE_BY_UPPER.get(ex) if ex else None
                if ex and not forced:
                    print(f"  {w}: bilinmeyen borsa, otomatik seçilecek")
                items.setdefault(coin, forced)
    return list(items.items())


# ----------------------------------------------------------------------- ana
def main():
    items = load_coins()
    state = load_state()
    cache = state["exchange"]
    now = time.time()

    print(f"{len(items)} coin kontrol ediliyor (eşik %{THRESHOLD:g}, {WINDOW} dk, "
          f"min hacim {fmt_usd(MIN_VOL)})")
    # Hiçbir borsada bulunamayan coinler REPICK_HOURS saat boyunca tekrar aranmaz
    miss_cache = state.setdefault("missing", {})
    # (anlık borsa hatası yüzünden atlanmasın diye en az 3 kez üst üste bulunamamış olmalı)
    skip = {c for c, v in miss_cache.items()
            if isinstance(v, list) and v[1] >= 3 and now - v[0] < REPICK_HOURS * 3600}
    run_items = items if TEST_MODE else [it for it in items if it[0] not in skip]
    t_start = time.time()
    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(lambda it: safe_check(it, cache), run_items))
    print(f"veri çekme süresi: {time.time() - t_start:.0f} sn "
          f"({len(run_items)} coin, {len(items) - len(run_items)} bulunamayan atlandı)")

    found, missing, alerts, drops = [], [], [], []
    missing += [c for c, _ in items if c in skip and not TEST_MODE]
    state.setdefault("drop_alerts", {})
    for res in results:
        coin = res["coin"]
        if res["missing"]:
            missing.append(coin)
            prev = miss_cache.get(coin)
            n = prev[1] + 1 if isinstance(prev, list) and now - prev[0] < REPICK_HOURS * 3600 else 1
            miss_cache[coin] = [now if n < 3 or not isinstance(prev, list) or prev[1] < 3 else prev[0], n]
            continue
        miss_cache.pop(coin, None)
        found.append(res)
        old = cache.get(coin)
        if not (isinstance(old, dict) and old.get("ex") == res["ex"]):
            cache[coin] = {"ex": res["ex"], "vol24": res["vol24"], "ts": now}
        print(f"  {coin:<10} {res['pct']:+7.2f}%  {fmt_price(res['ref'])} -> "
              f"{fmt_price(res['price'])}  ({res['ex']}, {WINDOW}dk {fmt_usd(res['vol_win'])}, "
              f"24s {fmt_usd(res['vol24'])})")

        if res["pct"] >= THRESHOLD:
            if res["vol_win"] < MIN_VOL:
                print(f"    hacim düşük ({fmt_usd(res['vol_win'])}), alarm verilmedi")
                continue
            if now - state["alerts"].get(coin, 0) >= COOLDOWN * 60:
                alerts.append(res)
                state["alerts"][coin] = now
            else:
                print("    bekleme süresinde, tekrar bildirilmedi")

        if DROP_SCAN and res["pct"] <= -THRESHOLD:
            if res["vol_win"] < MIN_VOL:
                print(f"    hacim düşük ({fmt_usd(res['vol_win'])}), düşüş alarmı verilmedi")
            elif now - state["drop_alerts"].get(coin, 0) >= COOLDOWN * 60:
                drops.append(res)
                state["drop_alerts"][coin] = now
            else:
                print("    düşüş: bekleme süresinde")

    # ---- Teknik AL taraması
    # Kırılım anında fiyat aşırı uzamışsa AL verilmez; coin izlemeye alınır ve
    # fiyat kırılım seviyesine geri çekilip dönünce AL verilir.
    buys, rebounds = [], []
    an_map = {}
    state.setdefault("buy_alerts", {})
    state.setdefault("rebound_alerts", {})
    watch = state.setdefault("watch", {})
    dwatch = state.setdefault("dwatch", {})
    if BUY_SCAN or DROP_SCAN:
        cand = [r for r in found
                if r["coin"] in watch or r["coin"] in dwatch
                or r["vol_win"] >= MIN_VOL]
        with ThreadPoolExecutor(WORKERS) as pool:
            ans = list(pool.map(analyze_coin, cand))
        pumped = {r["coin"] for r in alerts}
        dropped = {r["coin"] for r in drops}
        for r, an in zip(cand, ans):
            coin = r["coin"]
            if not an:
                continue
            an_map[coin] = (r, an)
            # ---- Düşüş sonrası dipten dönüş izleme
            if DROP_SCAN:
                if coin in dwatch:
                    verdict, info = check_drop_watch(dwatch[coin], an, now)
                    if verdict == "al":
                        rebounds.append((r, info))
                        state["rebound_alerts"][coin] = now
                        del dwatch[coin]
                        print(f"  {coin}: dipten dönüş TEPKİ AL")
                    elif verdict == "iptal":
                        del dwatch[coin]
                        print(f"  {coin}: düşüş izlemesi bitti ({info})")
                elif coin not in dropped:
                    fall = (an["price"] - an["high_3h"]) / an["high_3h"] * 100
                    if (fall <= -SLOW_DROP and r["vol_win"] >= MIN_VOL and
                            now - state["rebound_alerts"].get(coin, 0) >= REBOUND_COOLDOWN * 60):
                        dwatch[coin] = {"ref": an["high_3h"], "low": min(an["low_recent"], an["price"]),
                                        "ts": now, "ts_low": now}
                        print(f"  {coin}: 3 saatte %{fall:.1f} düştü, dönüş için izlemeye alındı")
            if not BUY_SCAN:
                continue
            if coin in watch:
                verdict, info = check_watch(watch[coin], an, now)
                if verdict == "al":
                    buys.append((r, info, "geri"))
                    state["buy_alerts"][coin] = now
                    del watch[coin]
                    print(f"  {coin}: geri çekilme AL")
                elif verdict == "iptal":
                    del watch[coin]
                    print(f"  {coin}: izleme bitti ({info})")
                continue
            if now - state["buy_alerts"].get(coin, 0) < BUY_COOLDOWN * 60:
                continue
            if an["breakout"] and an["extended"]:
                watch[coin] = {"level": an["level"], "peak": an["price"], "ts": now}
                print(f"  {coin}: kırılım ama aşırı uzamış, izlemeye alındı "
                      f"(seviye {fmt_price(watch[coin]['level'])})")
            elif coin not in pumped and an["signal"] == "AL" and an["score"] == 4:
                buys.append((r, an, "kirilim"))
                state["buy_alerts"][coin] = now
                print(f"  {coin}: teknik AL (4/4)")

    # ---- 15 dakikalık "yakın olanlar" özeti
    digest = None
    if DIGEST_MIN and (TEST_MODE or now - state.get("last_digest", 0) >= DIGEST_MIN * 60 - 90):
        digest = build_digest(an_map, watch, dwatch, {r["coin"] for r, *_ in buys} |
                              {r["coin"] for r, _ in rebounds})

    global TRY_RATE
    if buys or alerts or drops or rebounds or digest or TEST_MODE:
        TRY_RATE = get_try_rate()

    ok = True
    if buys:
        buys.sort(key=lambda x: -x[1]["vol_ratio"])
        blocks = ["🟢 Teknik AL sinyali"]
        for r, an, kind in buys:
            blocks.append(("↩️ Geri çekilme alımı\n" if kind == "geri" else "💥 Taze kırılım\n")
                          + alert_text(r, an, head="📈"))
        blocks.append("ℹ️ Kural bazlı otomatik sinyal, yatırım tavsiyesi değildir.")
        if not send_telegram("\n\n".join(blocks)):
            ok = False
            for r, _, _ in buys:               # gönderilemedi: bir sonraki çalışmada tekrar dene
                state["buy_alerts"].pop(r["coin"], None)

    if alerts:
        alerts.sort(key=lambda r: -r["pct"])
        blocks = [alert_text(r, analyze_coin(r)) for r in alerts]
        blocks.append("ℹ️ Kural bazlı otomatik sinyal, yatırım tavsiyesi değildir.")
        if not send_telegram("\n\n".join(blocks)):
            ok = False
            for r in alerts:
                state["alerts"].pop(r["coin"], None)

    if rebounds:
        blocks = ["🟢 Dipten dönüş sinyali"]
        blocks += ["↩️ Sert düşüş sonrası tepki\n" + alert_text(r, an, head="📈") for r, an in rebounds]
        blocks.append("ℹ️ Kural bazlı otomatik sinyal, yatırım tavsiyesi değildir.")
        if not send_telegram("\n\n".join(blocks)):
            ok = False
            for r, _ in rebounds:
                state["rebound_alerts"].pop(r["coin"], None)

    if drops:
        drops.sort(key=lambda r: r["pct"])
        blocks = []
        for r in drops:
            an_d = analyze_coin(r, "down")
            txt = alert_text(r, an_d, head="📉")
            if not an_d or an_d["signal"] != "TEPKİ AL":
                dwatch[r["coin"]] = {"ref": r["ref"], "low": min(r["low_win"], r["price"]),
                                     "ts": now, "ts_low": now}
                txt += f"\n👀 Dipten dönüş için {DROP_WATCH_HOURS} saat izleniyor"
            blocks.append(txt)
        blocks.append("ℹ️ Kural bazlı otomatik sinyal, yatırım tavsiyesi değildir.")
        if not send_telegram("\n\n".join(blocks)):
            ok = False
            for r in drops:
                state["drop_alerts"].pop(r["coin"], None)

    if digest:
        if send_telegram(digest()):
            state["last_digest"] = now
        else:
            ok = False

    if TEST_MODE:
        lines = [
            "✅ Coin alarm çalışıyor",
            f"Eşik: %{THRESHOLD:g} / {WINDOW} dk · min hacim {fmt_usd(MIN_VOL)} · "
            f"tekrar bildirim arası {COOLDOWN} dk",
            f"Düşüş alarmı: {'açık (%' + format(THRESHOLD, 'g') + '+ düşüş, tepki analizi, ' + str(DROP_WATCH_HOURS) + ' saat dipten dönüş izleme)' if DROP_SCAN else 'kapalı'}",
            f"USDT/TL kuru: {TRY_RATE:.2f}" if TRY_RATE else "USDT/TL kuru: alınamadı",
            f"Teknik AL taraması: {'açık (taze kırılım veya geri çekilme, aynı coin ' + str(BUY_COOLDOWN // 60) + ' saatte bir)' if BUY_SCAN else 'kapalı'}",
            "",
        ]
        for r in sorted(found, key=lambda r: r["coin"]):
            warn = " ⚠️" if r["vol24"] < MIN_VOL * 20 else ""
            lines.append(f"{r['coin']}: {r['pct']:+.2f}% · {px(r['price'])} "
                         f"({r['ex']}, 24s {fmt_usd(r['vol24'])}){warn}")
        for coin in missing:
            lines.append(f"{coin}: hiçbir borsada bulunamadı ❌")
        dw = state.get("dwatch", {})
        if dw:
            lines.append("")
            lines.append("👀 Dipten dönüş beklenen düşüşler:")
            for coin, x in dw.items():
                lines.append(f"{coin}: dip {px(x['low'])}, düşüş öncesi {px(x['ref'])}")
        w = state.get("watch", {})
        if w:
            lines.append("")
            lines.append("👀 Geri çekilme beklenen kırılımlar:")
            for coin, x in w.items():
                lines.append(f"{coin}: alım bölgesi {px(x['level'])}, zirve {px(x['peak'])}")
        lines.append("")
        lines.append("⚠️ = günlük hacmi düşük, alarmı nadiren geçer")
        ok = send_telegram("\n".join(lines)) and ok

        if found:
            top = max(found, key=lambda r: r["pct"])
            sample = alert_text(top, analyze_coin(top))
            ok = send_telegram("🧪 Örnek analiz (eşik aranmadan)\n\n" + sample) and ok
            if DROP_SCAN:
                bot = min(found, key=lambda r: r["pct"])
                sample = alert_text(bot, analyze_coin(bot, "down"), head="📉")
                ok = send_telegram("🧪 Örnek düşüş analizi (eşik aranmadan)\n\n" + sample) and ok

    save_state(state)

    if missing:
        print("Bulunamayan coinler:", ", ".join(missing))
    if not TOKEN or not CHAT_ID:
        print("HATA: Telegram secret'ları eksik.")
        sys.exit(1)
    if not ok:
        sys.exit(1)


def safe_check(item, cache):
    try:
        return check_coin(item, cache)
    except Exception as e:
        print(f"  {item[0]}: {type(e).__name__} {e}")
        return {"coin": item[0], "missing": True}


if __name__ == "__main__":
    main()
