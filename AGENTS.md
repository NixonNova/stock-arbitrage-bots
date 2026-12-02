# AGENTS.md

Paper monitor that compares Futu US stock books with Binance bStocks (`*USDT`). Simulation only: no live orders.

## Layout

- `arbitrage.py` — single entry point (quotes, fees, sim fills, logs)
- `run.bat` — runs `arbitrage.py` with `.venv\Scripts\python.exe` (forwards args)
- `requirements.txt` — `futu-api`, `websocket-client`
- `docs/` — Futu OpenAPI / OpenD reference (do not treat as runtime config)
- `.venv/` — local interpreter; never commit

## Run

Futu OpenD must be logged in at `127.0.0.1:11111` (override with `FUTU_OPEND_HOST` / `FUTU_OPEND_PORT`).

```powershell
.\run.bat 1 SPCXB 2 US.SPCX
.\.venv\Scripts\python.exe arbitrage.py 1 CRCLB 2 US.CRCL
```

Do not use system `python`; it lacks `futu`. One process per pair. CLI is two `(exchange_id, symbol)` pairs, order-independent:

| Id | Exchange | Symbol |
| --- | --- | --- |
| 1 | Binance | Base ticker, always quoted as `<SYMBOL>USDT` (`SPCXB` → `SPCXBUSDT`; do not drop the `B`) |
| 2 | Futu | Full code (`US.SPCX`, `US.CRCL`, `US.NVDA`) |

Known pairs: SpaceX `1 SPCXB 2 US.SPCX`, Circle `1 CRCLB 2 US.CRCL`, NVIDIA `1 NVDAB 2 US.NVDA`.

## Logging

Square-bracket prefixes. Keep this shape unless the user asks to change it.

- `[Balance]` then `[Config]` at startup
- Per venue quote: `[Futu] BUY v Bina +x.xxxx% | SELL v Bina +x.xxxx%` (and `[Bina]` the other way). One line per book change. Yellow ANSI when `pct >= MIN_PROFIT_PCT`
- `[Trade] YYYY-MM-DD HH:MM:SS BUY … / SELL … qty=… net=$… +x.xxxx%` only when a **sim fill** clears min profit
- Trade file: `{futu_ticker}.log` next to `arbitrage.py` (e.g. `US.SPCX` → `spcx.log`). Create on first trade, then append. Timestamp on every file line. Do not write quote ticks to the file
- `[Beat]` every 5 minutes

Fee-adjusted net: buy ask + buy fee vs sell bid − sell fee. Qty is `min(TRADE_QTY, buy.ask_qty, sell.bid_qty)`. At `TRADE_QTY=1`, Futu US floors (~$0.99 + $1.00) dominate; matched books print about −1.3% to −1.5%. Thin overnight books can print large negatives; those are not trades.

## Config (env)

| Var | Default | Meaning |
| --- | --- | --- |
| `MIN_PROFIT_PCT` | `0.02` | Percent, not fraction |
| `TRADE_QTY` | `1` | Target size |
| `BINANCE_TAKER_FEE` | `0.001` | 0.10% |
| `FUTU_TAKER_FEE` | unset | Optional percent; else US per-share mins |

## Do

- Stay simulation-only unless the user explicitly asks for live orders
- Use the project venv for any run or install
- Keep Binance reads public (`bookTicker` REST + WS); no Binance API key for quotes
- Preserve 4-char log tags (`Futu`, `Bina`)

## Don’t

- Place, cancel, or unlock live Futu/Binance orders
- Commit `.env`, `*.log`, `.venv/`, or paste `[Balance] Account:` numbers
- Hardcode tickers; they come from CLI
- Log `[Arb]` (removed). Don’t duplicate ticker on every quote line
- Activate the venv as a requirement; call `.venv\Scripts\python.exe` instead
