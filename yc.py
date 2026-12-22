"""Bots estilo YC adaptados a cripto. Avisan por Telegram; NO abren órdenes.
LONG : ruptura de máximos con volumen y funding bajo o negativo.
SHORT: ruptura fallida tras una subida fuerte, con funding muy positivo.
    python yc_long.py  |  python yc_short.py        (en vivo)
    python yc.py long|short --top 30 --days 30      (backtest)"""
import argparse, os, time
from concurrent.futures import ThreadPoolExecutor
import bot, exchange, lineas
from strategy import TF_MS, env

TF, DAY = "5m", lineas.DAY
STEP, PER_DAY = TF_MS[TF], DAY // TF_MS[TF]
LOOK = env("YC_LOOKBACK", 48)                 # velas del máximo a romper (4 h)
VOL = env("YC_VOL", 2.0)                      # volumen de la ruptura / media de 20
MIN_VOL = env("YC_MIN_VOLUME", 0.0)          # volumen 24 h en USDT; 0 = todas las cripto
FUND_LONG = env("YC_FUNDING_LONG", 0.00005)   # largo: funding <= 0,005 %
FUND_SHORT = env("YC_FUNDING_SHORT", 0.0001)  # corto: funding >= 0,01 %
RR = env("YC_RR", 2.0)
MAX_OPEN = env("YC_MAX_OPEN", 3)
MAX_LOSSES = env("YC_MAX_LOSSES", 2)          # pérdidas seguidas en el día y para
HOURS = env("YC_HOURS", "7-17")               # horas UTC con señales nuevas
WEEKENDS = env("YC_WEEKENDS", 0)
cfg = lineas.cfg
lineas.TF = TF

def in_session(t_ms):
    g = time.gmtime(t_ms / 1000)
    a, b = map(int, HOURS.split("-"))
    return a <= g.tm_hour < b and (WEEKENDS or g.tm_wday < 5)

def signals(c, s):
    """[(índice de la vela, SL)] usando solo velas cerradas. s=1 largo, -1 corto."""
    out, atr, fast, slow, broke = [], None, None, None, None
    for i, (t, o, h, l, close, v) in enumerate(c):
        pc = c[i - 1][4] if i else close
        tr = max(h - l, abs(h - pc), abs(l - pc))
        atr = tr if atr is None else (atr * 13 + tr) / 14
        fast = close if fast is None else fast + (close - fast) * 2 / 10
        slow = close if slow is None else slow + (close - slow) * 2 / 51
        if i < max(PER_DAY, LOOK + 20):
            continue
        level = max(x[2] for x in c[i - LOOK:i])
        strong = v >= VOL * sum(x[5] for x in c[i - 20:i]) / 20
        change = close / c[i - PER_DAY][4] - 1
        sl = None
        if s == 1:
            near_high = h > l and (close - l) / (h - l) >= 0.7
            if pc <= level < close and strong and near_high and fast > slow and 0.05 <= change <= 0.25:
                sl = level - 0.5 * atr
        else:
            if broke and (i - broke["i"] > 5):
                broke = None
            if broke:
                broke["top"] = max(broke["top"], h)
                if close < broke["level"] - 0.1 * atr:       # pierde el nivel: ruptura fallida
                    if change >= 0.10:
                        sl = broke["top"] + 0.3 * atr
                    broke = None
            elif h > level and pc <= level and strong:
                if close < level - 0.1 * atr:                # falla en la misma vela
                    if change >= 0.10:
                        sl = h + 0.3 * atr
                else:
                    broke = {"i": i, "level": level, "top": h}
        if sl is not None:
            out.append((i, sl))
    return out

def plan(price, sl, s):
    """(TP, riesgo) o None si el SL ya está pasado o los costes pesan demasiado."""
    risk = (price - sl) * s
    if risk <= 0 or price * cfg.cost / 100 / risk > cfg.max_cost_r:
        return None
    return price + s * RR * risk, risk

def funding_ok(rate, s):
    return rate <= FUND_LONG if s == 1 else rate >= FUND_SHORT

# ─────────── En vivo ───────────
def close(st, sym, end, why):
    lineas.close_position(st, sym, end, why)
    day = int(time.time() * 1000) // DAY
    if st.get("day") != day:
        st["day"], st["losses"] = day, 0
    st["losses"] = st["losses"] + 1 if st["results"][-1] <= 0 else 0
    if st["losses"] == MAX_LOSSES:
        st["stop_day"] = day
        bot.send(f"⛔ {MAX_LOSSES} pérdidas seguidas: no hay señales nuevas hasta mañana (UTC)")
    bot.save(st)

def settle(st):
    for sym, p in list(st["open"].items()):
        try:
            need = min(1000, int((time.time() * 1000 - p["t"]) // STEP) + 2)
            after = [k for k in exchange.klines(sym, TF, need) if k[0] >= p["t"]]
        except RuntimeError as e:
            bot.log.warning(e)
            continue
        s = p["side"]
        res = lineas.resolve(p["entry"] * s, p["sl"] * s, p["tp"] * s, lineas.mirror(after, s))
        if res:
            close(st, sym, res[1] * s, res[2])

candles = {}      # {par: últimas 600 velas}; tras el primer escaneo solo se piden las nuevas

def recent(sym):
    old = candles.get(sym)
    missing = int((time.time() * 1000 - old[-1][0]) // STEP) if old else 600
    if missing >= 600:
        rows = exchange.klines(sym, TF, 600)
    else:
        merged = {k[0]: k for k in old}
        merged.update((k[0], k) for k in exchange.klines(sym, TF, missing + 2))
        rows = [merged[t] for t in sorted(merged)][-600:]
    if rows:
        candles[sym] = rows
    return rows

def scan_one(sym, s):
    try:
        c = recent(sym)
        if not c or time.time() * 1000 - c[-1][0] > 2 * STEP:
            return None
        found = signals(c, s)
        if found and found[-1][0] == len(c) - 1:
            return sym, c[-1][0], found[-1][1], c[-1][4]
    except Exception as e:
        bot.log.warning("%s: %s", sym, e)
    return None

def candidates(syms, s):
    """Con una sola petición descarta las monedas que no pueden dar señal por su cambio en 24 h."""
    low, high = (0.03, 0.35) if s == 1 else (0.07, float("inf"))   # con margen sobre la regla
    try:
        change = {x["symbol"]: float(str(x["priceChangePercent"]).rstrip("%")) / 100
                  for x in exchange._get("/openApi/swap/v2/quote/ticker")}
    except (RuntimeError, KeyError, TypeError, ValueError) as e:
        bot.log.warning("Sin cambio 24 h, se escanean todas: %s", e)
        return syms
    return [x for x in syms if low <= change.get(x, 0) <= high]

def scan_all(s):
    """Corre en segundo plano: no toca el estado ni envía mensajes."""
    start = time.time()
    syms = exchange.symbols(MIN_VOL)
    with ThreadPoolExecutor(lineas.WORKERS) as pool:
        picked = candidates(syms, s)
        found = [x for x in pool.map(lambda x: scan_one(x, s), picked) if x]
    bot.log.info("De %d monedas, %d cumplen el cambio en 24 h", len(syms), len(picked))
    return len(syms), found, time.time() - start

def enter(st, s, found):
    now = int(time.time() * 1000)
    if st.get("stop_day") == now // DAY:
        return
    for sym, t, sl, ref in found:
        if len(st["open"]) >= MAX_OPEN:
            break
        if sym in st["open"] or st["seen"].get(sym) == t:
            continue
        try:
            rate = float(exchange._get("/openApi/swap/v2/quote/premiumIndex", {"symbol": sym})["lastFundingRate"])
            price = exchange.price(sym)
        except (RuntimeError, KeyError, TypeError, ValueError) as e:
            bot.log.warning("%s: %s", sym, e)
            continue
        p = plan(price, sl, s)
        why = ("funding %+.4f%%" % (rate * 100) if not funding_ok(rate, s)
               else "SL ya pasado o demasiado cerca para los costes" if not p
               else "el precio ya se escapó" if (price - ref) * s / p[1] > bot.MAX_DRIFT_R else None)
        if why:
            bot.log.info("%s descartada: %s", sym, why)
            continue
        tp, risk = p
        size = bot.RISK / (risk / price + cfg.cost / 100)
        head = "🟢 LONG (ruptura)" if s == 1 else "🔴 SHORT (ruptura fallida)"
        if bot.send(f"{head}\n{sym} ({TF})\nEntrada: {price:g}\nSL: {sl:g}\nTP: {tp:g}\n"
                    f"Funding: {rate * 100:+.4f}%\nPosición ≈ {size:.0f} USDT para arriesgar {bot.RISK:g}"):
            st["open"][sym] = {"side": s, "entry": price, "sl": sl, "tp": tp, "t": now - now % STEP + STEP}
            st["seen"][sym] = t
            bot.save(st)
def watch(st, s):
    if not st["open"]:
        return
    prices, now = exchange.prices(), time.time() * 1000
    for sym, p in list(st["open"].items()):
        x = prices.get(sym)
        if x is None:
            continue
        if (x - p["sl"]) * s <= 0:
            close(st, sym, p["sl"], "SL")
        elif (x - p["tp"]) * s >= 0:
            close(st, sym, p["tp"], "TP")
        elif now - p["t"] >= cfg.max_hold * STEP:
            close(st, sym, x, "Tiempo")

def live(side):
    s = 1 if side == "long" else -1
    name = f"TELEGRAM_TOKEN_YC_{side.upper()}"
    bot.TOKEN = os.getenv(name, "").strip()      # token propio: dos bots no pueden compartirlo
    if not bot.TOKEN or not bot.CHAT:
        raise SystemExit(f"Faltan {name} y/o TELEGRAM_CHAT_ID")
    bot.STATE = bot.DATA_DIR / f"state_yc_{side}.json"
    bot.cfg.mode, bot.cfg.max_side, bot.TF = f"YC {side}", MAX_OPEN, TF
    st, done = bot.load(), 0
    background, job = ThreadPoolExecutor(1), None    # el escaneo no frena SL/TP ni comandos
    bot.send(f"🤖 Bot YC {side.upper()} iniciado. Señales {HOURS} h UTC. Comandos: /stats /abiertas /ping")
    while True:
        try:
            bar = int((time.time() * 1000 - 3000) // STEP)
            if bar != done and job is None:
                settle(st)
                if in_session(time.time() * 1000):
                    job = background.submit(scan_all, s)
                done = bar
            if job and job.done():
                finished, job = job, None
                total, found, secs = finished.result()
                enter(st, s, found)
                bot.log.info("Escaneados %d en %.0f s | patrones %d | abiertas %d",
                             total, secs, len(found), len(st["open"]))
            watch(st, s)
            bot.commands(st)
            bot.save(st)
        except Exception:
            bot.log.exception("Fallo en el ciclo")
            time.sleep(20)
        time.sleep(3)

# ─────────── Backtest ───────────
def simulate(c, found, rates, s):
    """[(t entrada, t salida, R)]. Entra en la apertura de la vela siguiente. rates=[(t, funding)]."""
    trades = []
    for i, sl in found:
        if i + 1 >= len(c):
            continue
        t, price = c[i + 1][0], c[i + 1][1]
        past = [r for rt, r in rates if rt <= t]
        p = plan(price, sl, s)
        if not past or not funding_ok(past[-1], s) or not p or not in_session(t):
            continue
        res = lineas.resolve(price * s, sl * s, p[0] * s, lineas.mirror(c[i + 1:i + 1 + cfg.max_hold], s))
        if res:
            r = (res[1] - price * s) / p[1] - price * cfg.cost / 100 / p[1]
            trades.append((t, res[0], r))
    return trades

def limits(trades):
    """Aplica MAX_OPEN, una posición por par y la parada diaria."""
    kept = []
    for t_in, t_out, r, sym in sorted(trades):
        active = [k for k in kept if k[1] >= t_in]
        today = sorted((k for k in kept if k[1] < t_in and k[1] // DAY == t_in // DAY), key=lambda k: k[1])
        streak, stopped = 0, False
        for k in today:
            streak = streak + 1 if k[2] <= 0 else 0
            stopped = stopped or streak >= MAX_LOSSES
        if not stopped and len(active) < MAX_OPEN and all(k[3] != sym for k in active):
            kept.append((t_in, t_out, r, sym))
    return kept

def backtest():
    a = argparse.ArgumentParser()
    a.add_argument("side", choices=("long", "short"))
    a.add_argument("--top", type=int, default=30)
    a.add_argument("--days", type=int, default=30)
    args = a.parse_args()
    s, trades = 1 if args.side == "long" else -1, []
    syms = exchange.symbols(MIN_VOL)[:args.top]
    for n, sym in enumerate(syms, 1):
        print(f"{n}/{len(syms)} {sym}", flush=True)
        try:
            c = exchange.klines(sym, TF, (args.days + 1) * PER_DAY)
            data = exchange._get("/openApi/swap/v2/quote/fundingRate", {"symbol": sym, "limit": 1000})
            rates = sorted((int(x["fundingTime"]), float(x["fundingRate"])) for x in data)
            trades += [(*x, sym) for x in simulate(c, signals(c, s), rates, s)]
        except (RuntimeError, KeyError, ValueError) as e:
            print(e)
    tr = limits(trades)
    cut = int(len(tr) * 0.7)
    for name, part in (("70% inicial", tr[:cut]), ("30% final", tr[cut:])):
        r = [x[2] for x in part]
        print(f"{name}: " + (f"ops {len(r)} | acierto {100 * sum(x > 0 for x in r) / len(r):.1f}% | "
              f"media {sum(r) / len(r):+.3f}R | neto {sum(r):+.1f}R | peor racha {lineas.drawdown(r):.1f}R"
              if r else "sin operaciones"))

if __name__ == "__main__":
    backtest()
