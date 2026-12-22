"""Compara temporalidades con datos reales de BingX. No envía órdenes.
En Railway: Start Command `python comparar.py long` (o `short`); al terminar, vuelve a `python main.py`."""
import os, sys, time
import bot, exchange, lineas
from strategy import TF_MS

DAYS, TOP, DAY = 14, 30, lineas.DAY

def main():
    side = "short" if "short" in sys.argv[1:] else "long"
    s = 1 if side == "long" else -1
    bot.TOKEN = os.getenv(f"TELEGRAM_TOKEN_{side.upper()}", "").strip() or bot.TOKEN
    trades = {tf: [] for tf in ("1m", "5m", "15m", "30m")}
    for n, sym in enumerate(exchange.symbols(bot.MIN_VOL)[:TOP], 1):
        bot.log.info("%d/%d %s", n, TOP, sym)
        try:
            lv = lineas.levels(exchange.klines(sym, "1h", DAYS * 24 + 360),
                               exchange.klines(sym, "5m", DAYS * 288 + 300), s)
            start = int(time.time() * 1000) - DAYS * DAY
            for tf in trades:
                c = exchange.klines(sym, tf, DAYS * DAY // TF_MS[tf])
                trades[tf] += [(*x, sym) for x in lineas.run(c, *lv, s)[1] if x[0] >= start]
        except RuntimeError as e:
            bot.log.warning("%s: %s", sym, e)
    half = time.time() * 1000 - DAYS * DAY / 2
    out = [f"{side.upper()}, {TOP} monedas, {DAYS} días (R = ganancia / riesgo, con costes)"]
    for tf, tr in trades.items():
        tr = lineas.portfolio(tr)
        avg = lambda p: sum(x[2] for x in p) / len(p) if p else 0
        out.append(f"{tf}: {len(tr) / DAYS:.1f} ops/día | media {avg(tr):+.3f}R | "
                   f"1ª mitad {avg([x for x in tr if x[0] < half]):+.3f}R | "
                   f"2ª mitad {avg([x for x in tr if x[0] >= half]):+.3f}R")
    text = "\n".join(out)
    print(text, flush=True)
    if bot.TOKEN and bot.CHAT:
        bot.send(text)

if __name__ == "__main__":
    main()
    while True:            # evita que Railway lo reinicie y repita la prueba
        time.sleep(3600)
