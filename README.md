# Bot YC LONG (BingX, solo cripto)

Escanea todos los perpetuos cripto USDT de BingX y avisa por Telegram. **No abre órdenes.**

## Railway
1. Sube el contenido de esta carpeta a un repositorio privado de GitHub (incluidos los archivos que empiezan por punto).
2. New Project -> Deploy from GitHub repo.
3. Settings -> Deploy -> Custom Start Command: `python main.py`
4. Añade un Volume en `/data` y deja una sola réplica.
5. Variables: las de `.env.example`. No subas tokens a GitHub.

Chat ID: escribe a tu bot y abre `https://api.telegram.org/bot<TOKEN>/getUpdates`.

## Backtest (en tu ordenador)
    pip install -r requirements.txt
    python yc.py long --top 100 --days 30

Comandos en Telegram: /stats /abiertas /ping
