"""Datos públicos de BingX (perpetuos USDT-M). No necesita API key."""
import logging, os, threading, time
import requests
from strategy import TF_MS

log = logging.getLogger("bot")
BASE = "https://open-api.bingx.com"
# BingX TradFi: acciones (NCSK), índices (NCSI), materias primas (NCCO) y divisas (NCFX)
NO_CRYPTO = ("NCSK", "NCSI", "NCCO", "NCFX")
_lock, _next = threading.Lock(), 0.0
# BingX: 500 peticiones / 10 s por IP (datos de mercado). 30/s deja margen.
GAP = 1 / min(45.0, max(1.0, float(os.getenv("REQ_PER_SEC", "30"))))
_session = requests.Session()           # reutiliza conexiones: mucho más rápido
_session.mount("https://", requests.adapters.HTTPAdapter(pool_maxsize=32))

def _get(path, params=None):
    global _next
    for attempt in range(4):
        with _lock:                      # máx. REQ_PER_SEC peticiones por segundo
            wait = _next - time.time()
            if wait > 0:
                time.sleep(wait)
            _next = time.time() + GAP
        try:
            r = _session.get(BASE + path, params=params, timeout=15)
            if r.status_code == 429:
                _cooldown(10)
            r.raise_for_status()
            j = r.json()
            if j.get("code") == 0:
                return j.get("data") or []
            err = f'{j.get("code")} {j.get("msg")}'
            if j.get("code") == 100410:          # límite de peticiones: frenan todos los hilos
                _cooldown(10)
        except (requests.RequestException, ValueError) as e:
            err = str(e)
        if attempt < 3:
            time.sleep(2 ** attempt)
    raise RuntimeError(f"BingX {path}: {err}")

def _cooldown(seconds):
    global _next
    with _lock:
        _next = max(_next, time.time() + seconds)

def is_crypto(symbol):
    return not symbol.startswith(NO_CRYPTO)

def price(symbol):
    """Último precio negociado (no el cierre de la última vela)."""
    return float(_get("/openApi/swap/v1/ticker/price", {"symbol": symbol})["price"])

def symbols(min_volume):
    """Pares cripto USDT activos, ordenados por volumen de 24 h."""
    def usable(sym):
        return sym.endswith("-USDT") and is_crypto(sym)
    contracts = _get("/openApi/swap/v2/quote/contracts")
    vols = {x["symbol"]: float(x.get("quoteVolume") or 0) for x in _get("/openApi/swap/v2/quote/ticker")}
    active = {x["symbol"] for x in contracts if usable(x["symbol"]) and str(x.get("status", 1)) == "1"}
    if not active:                    # BingX no marca ninguno activo: se filtra solo por volumen
        active = {sym for sym in vols if usable(sym)}
    found = sorted((s for s in active if vols.get(s, 0) >= min_volume), key=lambda s: -vols[s])
    if not found:
        log.warning("0 pares: contratos %d | con volumen %d | activos %d | mayor volumen %.0f | mínimo %.0f | "
                    "estados %s", len(contracts), len(vols), len(active),
                    max((vols.get(s, 0) for s in active), default=0), min_volume,
                    sorted({str(x.get("status")) for x in contracts})[:8])
    return found

def klines(symbol, tf, total=1000):
    """Últimas `total` velas CERRADAS, de antigua a reciente."""
    rows, end = {}, None
    while len(rows) < total:
        p = {"symbol": symbol, "interval": tf, "limit": min(1440, total - len(rows) + 2)}
        if end:
            p["endTime"] = end
        data = _get("/openApi/swap/v3/quote/klines", p)
        before = len(rows)
        for k in data:
            t = int(k["time"])
            if t + TF_MS[tf] <= time.time() * 1000:
                rows[t] = (t, float(k["open"]), float(k["high"]), float(k["low"]), float(k["close"]), float(k["volume"]))
        if len(rows) == before:
            break
        end = min(rows) - 1
    return [rows[t] for t in sorted(rows)][-total:]

def prices():
    """{símbolo: último precio} de todos los pares, en una sola petición."""
    return {x["symbol"]: float(x["price"]) for x in _get("/openApi/swap/v1/ticker/price")}
