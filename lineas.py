"""Entrada en la línea de atrapados, al PRIMER retorno. LONG: línea verde. SHORT: línea roja.
Avisa por Telegram; NO abre órdenes.
    python main.py                                 (SHORT en vivo)
    python lineas.py long|short --top 20 --days 10      (backtest)"""
import argparse, os, time
from concurrent.futures import ThreadPoolExecutor
import bot, exchange
from strategy import Cfg, TF_MS, env

DAY = 86_400_000
TF = env("LINE_TF", "5m")
TOP = max(0, env("MAX_SYMBOLS", 0))     # 0 = todas
WORKERS = env("WORKERS", 20)
NEAR = env("NEAR_ATR", 0.3)     # aviso previo para poner la orden límite
cfg = Cfg()

def levels(h1, m5, s):
    """{día: [mín ayer, anteayer, semana pasada]} y {día: mín primeros 5 min}. s=-1 usa máximos en espejo."""
    days, weeks = {}, {}
    for t, o, h, l, c, v in h1:
        x, d = (l if s == 1 else -h), t // DAY
        for table, key in ((days, d), (weeks, (d + 3) // 7)):     # semana de lunes a domingo, UTC
            table[key] = min(x, table.get(key, x))
    first = {t // DAY: (l if s == 1 else -h) for t, o, h, l, c, v in m5 if t % DAY == 0}
    lv = {d: [days.get(d - 1), days.get(d - 2), weeks.get((d + 3) // 7 - 1)] for d in set(days) | {max(days, default=0) + 1}}
    return lv, first

def mirror(candles, s):
    """En SHORT los precios van en negativo (máximos y mínimos se intercambian)."""
    return candles if s == 1 else [(t, -o, -l, -h, -x, v) for t, o, h, l, x, v in candles]

def run(candles, lv, first, s):
    """(líneas vivas, operaciones simuladas, líneas tocadas en la última vela)."""
    c = mirror(candles, s)
    zones, pend, trades, touched, atr = [], {}, [], [], None
    for i, (t, o, h, l, close, v) in enumerate(c):
        pc = c[i - 1][4] if i else close
        tr = max(h - l, abs(h - pc), abs(l - pc))
        prev_atr, atr = atr, tr if atr is None else (atr * 13 + tr) / 14
        if i < cfg.look + 1 or atr <= 0:
            continue
        for z in zones[:]:
            if i - z["born"] > cfg.life:
                zones.remove(z)
            elif z["armed"] and l <= z["line"]:            # primer toque: orden límite ejecutada
                zones.remove(z)
                if valid(z, z["atr"]):
                    res = simulate(z, c[i:i + cfg.max_hold], o)
                    if res:
                        trades.append((t, *res))       # (entrada, salida, R)
                    if i == len(c) - 1:
                        touched.append(z)
            else:
                z["armed"] = z["armed"] or close > z["line"] + cfg.away * atr
                z["atr"] = atr
        vol_avg = sum(x[5] for x in c[i - 20:i]) / 20
        d = t // DAY
        found = [min(x[3] for x in c[i - cfg.look:i])] + lv.get(d, [None] * 3)
        found.append(first.get(d) if t % DAY >= 300_000 else None)
        for name, level in zip(("local", "ayer", "anteayer", "semana", "5m"), found):
            p = pend.get(name)
            if p:
                p["ext"] = min(p["ext"], l)
                if close > p["line"] + cfg.buf * atr:        # vuelve dentro: atrapados
                    del pend[name]
                    if not any(abs(z["line"] - p["line"]) < 0.2 * atr for z in zones):
                        zones.append({"line": p["line"], "ext": p["ext"], "born": i, "t": t,
                                      "name": name, "atr": atr, "armed": False})
                elif i - p["born"] >= cfg.bars:
                    del pend[name]
            elif level is not None and close < level <= pc and v >= cfg.vol * vol_avg:
                pend[name] = {"line": level, "ext": l, "born": i}
    return zones, trades, touched

def plan(z, atr):
    """(entrada, SL, TP, riesgo) a partir de la línea."""
    sl = min(z["ext"] - 0.3 * atr, z["line"] - 0.6 * atr)
    risk = z["line"] - sl
    return z["line"], sl, z["line"] + cfg.rr * risk, risk

def valid(z, atr):
    entry, _, _, risk = plan(z, atr)
    return abs(entry) * cfg.cost / 100 / risk <= cfg.max_cost_r

def resolve(entry, sl, tp, after):
    """(t, precio de salida, motivo) o None. La misma regla en vivo y en backtest:
    SL y TP en la misma vela = SL; en la vela de entrada no cuenta el TP."""
    for n, (t, o, h, l, c, v) in enumerate(after):
        if l <= sl:
            return t, (min(o, sl) if n else sl), "SL"
        if n and h >= tp:
            return t, tp, "TP"
        if n + 1 >= cfg.max_hold:
            return t, c, "Tiempo"
    return None

def simulate(z, after, first_open):
    """(t salida, R neto) o None."""
    entry, sl, tp, risk = plan(z, z["atr"])
    entry = min(entry, first_open)
    cost = abs(entry) * cfg.cost / 100 / risk
    if entry <= sl:                       # la vela abre ya pasado el SL: antes contaba como ganancia
        return after[0][0], -cost
    res = resolve(entry, sl, tp, after)
    return (res[0], (res[1] - entry) / risk - cost) if res else None

# ─────────── En vivo ───────────
cache = {}
candles = {}      # {par: últimas 1000 velas}; después solo se piden las nuevas

def recent(sym):
    old, step = candles.get(sym), TF_MS[TF]
    missing = int((time.time() * 1000 - old[-1][0]) // step) if old else 1000
    if missing >= 1000:
        rows = exchange.klines(sym, TF, 1000)
    else:
        rows = dict((k[0], k) for k in old)
        rows.update((k[0], k) for k in exchange.klines(sym, TF, missing + 2))
        rows = [rows[t] for t in sorted(rows)][-1000:]
    if rows:
        candles[sym] = rows
    return rows

def scan(sym, s):
    try:
        day = int(time.time() * 1000) // DAY
        hit = cache.get(sym)
        if not hit or hit[0] != day:
            lv = levels(exchange.klines(sym, "1h", 400), exchange.klines(sym, "5m", 300), s)
            if day in lv[1]:                  # guarda solo si ya cerraron los primeros 5 min
                cache[sym] = (day, lv)
        else:
            lv = hit[1]
        zones, _, touched = run(recent(sym), *lv, s)
        return sym, zones, touched
    except Exception as e:
        bot.log.warning("%s: %s", sym, e)
        return sym, [], []

def close_position(st, sym, end, why):
    p = st["open"].pop(sym)
    s, risk = p["side"], abs(p["entry"] - p["sl"])
    r = (end - p["entry"]) * s / risk - p["entry"] * cfg.cost / 100 / risk
    st["results"] = (st["results"] + [r])[-1000:]
    bot.save(st)
    side = "LONG" if s == 1 else "SHORT"
    bot.send(f"{'✅' if r > 0 else '❌'} {side} {sym} cerrada por {why}: {r:+.2f}R\n{bot.stats(st)}")

def settle(st):
    """Revisa las velas cerradas de las posiciones abiertas: recupera mechas y caídas del bot."""
    step = TF_MS[TF]
    for sym, p in list(st["open"].items()):
        try:
            t0 = p["t"] - p["t"] % step
            need = min(1000, int((time.time() * 1000 - t0) // step) + 2)
            after = [k for k in exchange.klines(sym, TF, need) if k[0] >= t0]
        except Exception as e:
            bot.log.warning("%s: %s", sym, e)
            continue
        s = p["side"]
        res = resolve(p["entry"] * s, p["sl"] * s, p["tp"] * s, mirror(after, s))
        if res:
            close_position(st, sym, res[1] * s, res[2])

def signal_text(sym, z, s):
    entry, sl, tp, risk = (v * s for v in plan(z, z["atr"]))
    size = bot.RISK / (abs(risk) / entry + cfg.cost / 100)
    text = (f"{sym} ({TF}) línea {z['name']}\nEntrada: {entry:g}\nSL: {sl:g}\nTP: {tp:g}\n"
            f"Posición ≈ {size:.0f} USDT para arriesgar {bot.RISK:g}")
    return entry, sl, tp, text

def watch(st, zones, touched, prices, s):
    side = "LONG" if s == 1 else "SHORT"
    icon = "🟢" if s == 1 else "🔴"
    now = int(time.time() * 1000)
    for sym, p in list(st["open"].items()):
        if sym not in prices:
            continue
        x = prices[sym]
        why = ("SL" if (x - p["sl"]) * s <= 0 else "TP" if (x - p["tp"]) * s >= 0
               else "Tiempo" if now - p["t"] >= cfg.max_hold * TF_MS[TF] else None)
        if why:
            close_position(st, sym, p["sl"] if why == "SL" else p["tp"] if why == "TP" else x, why)

    def free(sym):
        return sym not in st["open"] and len(st["open"]) < cfg.max_open

    # Toques que el precio en vivo no llegó a ver (mecha rápida): la orden límite avisada se habría ejecutado
    for sym, zs in touched.items():
        for z in zs:
            key = f"{sym}|{z['t']}|{z['line']}"
            if st["seen"].get(key) != "avisada" or not free(sym):
                continue
            entry, sl, tp, text = signal_text(sym, z, s)
            if bot.send(f"{icon} {side} TOCADA en la última vela (si tenías la límite, está ejecutada)\n{text}"):
                step = TF_MS[TF]
                st["open"][sym] = {"side": s, "entry": entry, "sl": sl, "tp": tp, "t": now - now % step - step}
                st["seen"][key] = "fin"
                bot.save(st)

    for sym, zs in zones.items():
        if sym not in prices:
            continue
        x = prices[sym] * s
        for z in zs:
            key = f"{sym}|{z['t']}|{z['line']}"
            if not z["armed"] or st["seen"].get(key) == "fin" or not valid(z, z["atr"]) or not free(sym):
                continue
            entry, sl, tp, text = signal_text(sym, z, s)
            if x <= z["line"]:                        # solo el primer toque
                if x <= sl * s:
                    st["seen"][key] = "fin"
                elif bot.send(f"{icon} {side} TOCADA\n{text}"):
                    st["open"][sym] = {"side": s, "entry": entry, "sl": sl, "tp": tp, "t": now}
                    st["seen"][key] = "fin"
                    bot.save(st)
            elif x - z["line"] <= NEAR * z["atr"] and key not in st["seen"]:
                if bot.send(f"⏳ Prepara orden LÍMITE {side}\n{text}"):
                    st["seen"][key] = "avisada"
                    bot.save(st)
    st["seen"] = dict(list(st["seen"].items())[-5000:])

def scan_all(s):
    start = time.time()
    syms = exchange.symbols(bot.MIN_VOL)
    syms = syms[:TOP] if TOP else syms
    with ThreadPoolExecutor(WORKERS) as pool:
        found = list(pool.map(lambda x: scan(x, s), syms))
    return found, time.time() - start

def live(side):
    s = 1 if side == "long" else -1
    bot.TOKEN = os.getenv(f"TELEGRAM_TOKEN_{side.upper()}", "").strip() or bot.TOKEN
    bot.STATE = bot.DATA_DIR / f"state_{side}.json"
    bot.cfg.mode = f"líneas {side}"
    bot.TF = TF
    if not bot.TOKEN or not bot.CHAT:
        raise SystemExit(f"Faltan TELEGRAM_TOKEN_{side.upper()} y/o TELEGRAM_CHAT_ID")
    st, zones, done = bot.load(), {}, 0
    bot.log.info("Bot %s iniciado (%s), estado en %s", side.upper(), TF, bot.STATE)
    bot.send(f"🤖 Bot {side.upper()} iniciado ({TF})")
    background, job = ThreadPoolExecutor(1), None    # el escaneo no frena la vigilancia de precios
    while True:
        try:
            bar, touched = int((time.time() * 1000 - 3000) // TF_MS[TF]), {}
            if bar != done and job is None:
                settle(st)
                job, done = background.submit(scan_all, s), bar
            if job and job.done():
                finished, job = job, None
                found, secs = finished.result()
                zones = {sym: z for sym, z, _ in found}
                touched = {sym: t for sym, _, t in found}
                ready = sum(z["armed"] and valid(z, z["atr"]) for zs in zones.values() for z in zs)
                bot.log.info("Escaneados %d en %.0f s | líneas %d | operables %d | abiertas %d", len(found),
                             secs, sum(map(len, zones.values())), ready, len(st["open"]))
            watch(st, zones, touched, exchange.prices(), s)
            bot.commands(st)
            bot.save(st)
        except Exception:
            bot.log.exception("Fallo en el ciclo")
            time.sleep(20)
        time.sleep(2)

# ─────────── Backtest ───────────
def portfolio(trades):
    """Aplica los límites del bot en vivo: una posición por par y MAX_OPEN en total."""
    busy, kept = {}, []
    for t_in, t_out, r, sym in sorted(trades):
        busy = {k: v for k, v in busy.items() if v >= t_in}
        if sym not in busy and len(busy) < cfg.max_open:
            busy[sym] = t_out
            kept.append((t_in, t_out, r, sym))
    return kept

def drawdown(results):
    """Mayor caída desde un máximo, en R."""
    total = peak = worst = 0.0
    for r in results:
        total += r
        peak = max(peak, total)
        worst = max(worst, peak - total)
    return worst

def backtest():
    a = argparse.ArgumentParser()
    a.add_argument("side", choices=("long", "short"))
    a.add_argument("--top", type=int, default=20)
    a.add_argument("--days", type=int, default=10)
    args = a.parse_args()
    s, tr = 1 if args.side == "long" else -1, []
    for n, sym in enumerate(exchange.symbols(bot.MIN_VOL)[:args.top], 1):
        print(f"\r{n}/{args.top} {sym}          ", end="", flush=True)
        try:
            lv = levels(exchange.klines(sym, "1h", args.days * 24 + 360),
                        exchange.klines(sym, "5m", args.days * 288 + 300), s)
            tr += [(*x, sym) for x in run(exchange.klines(sym, TF, args.days * DAY // TF_MS[TF]), *lv, s)[1]]
        except RuntimeError as e:
            print(e)
    tr = portfolio(tr)
    cut = int(len(tr) * 0.7)
    for name, part in (("70% inicial", tr[:cut]), ("30% final", tr[cut:])):
        r = [x[2] for x in part]
        if r:
            print(f"\n{name}: ops {len(r)} | acierto {100 * sum(x > 0 for x in r) / len(r):.1f}% | "
                  f"media {sum(r) / len(r):+.3f}R | neto {sum(r):+.1f}R | peor racha {drawdown(r):.1f}R")
        else:
            print(f"\n{name}: sin operaciones")

if __name__ == "__main__":
    backtest()
