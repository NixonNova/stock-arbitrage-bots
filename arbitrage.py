"""Stream Futu and Binance top-of-book, log simulated arb after fees.

Requires Futu OpenD running and logged in, typically at 127.0.0.1:11111.

  python arbitrage.py 1 SPCXB 2 US.SPCX

Exchange ids: 1=Binance (always quoted as <symbol>USDT), 2=Futu.

Press Ctrl+C to stop. No live orders are placed.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime

from futu import (
    Currency,
    OpenQuoteContext,
    OpenSecTradeContext,
    OrderBookHandlerBase,
    RET_ERROR,
    RET_OK,
    SecurityFirm,
    SubType,
    TrdEnv,
    TrdMarket,
)
from websocket import WebSocketApp

HOST = os.getenv("FUTU_OPEND_HOST", "127.0.0.1")
PORT = int(os.getenv("FUTU_OPEND_PORT", "11111"))
CONNECT_TIMEOUT_SEC = 3
HEARTBEAT_INTERVAL_SEC = 5 * 60

EXCHANGE_BINANCE = 1
EXCHANGE_FUTU = 2


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


# Same default as NixonNova/arbitrage-bots: net % after taker fees.
MIN_PROFIT_PCT = _env_float("MIN_PROFIT_PCT", 0.02)
TRADE_QTY = _env_float("TRADE_QTY", 1.0)
BINANCE_TAKER_FEE = _env_float("BINANCE_TAKER_FEE", 0.001)
# Optional percent override; if unset, use Futu US per-share schedule.
FUTU_TAKER_FEE = os.getenv("FUTU_TAKER_FEE")
FUTU_COMMISSION_PER_SHARE = _env_float("FUTU_COMMISSION_PER_SHARE", 0.0049)
FUTU_COMMISSION_MIN = _env_float("FUTU_COMMISSION_MIN", 0.99)
FUTU_PLATFORM_PER_SHARE = _env_float("FUTU_PLATFORM_PER_SHARE", 0.005)
FUTU_PLATFORM_MIN = _env_float("FUTU_PLATFORM_MIN", 1.00)

_print_lock = threading.Lock()
_stop_event = threading.Event()

ANSI_YELLOW = "\x1b[1;93m"
ANSI_RESET = "\x1b[0m"


@dataclass(frozen=True)
class PairConfig:
    futu_code: str
    binance_symbol: str


def _configure_stdio() -> None:
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    try:
        import ctypes

        handle = ctypes.windll.kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint()
        if ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            ctypes.windll.kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def log(prefix: str, message: str, *, error: bool = False) -> None:
    stream = sys.stderr if error else sys.stdout
    with _print_lock:
        print(f"[{prefix}] {message}", file=stream, flush=True)


def ensure_opend_running(host: str, port: int) -> None:
    try:
        with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_SEC):
            return
    except OSError as exc:
        raise RuntimeError(
            f"OpenD is not reachable at {host}:{port} ({exc}). "
            "Install and start Futu OpenD, log in with your Futu ID, "
            "then run this script again. OpenD download: "
            "https://www.futunn.com/download/OpenAPI"
        ) from exc


def _fmt_money(value) -> str:
    if value is None:
        return "N/A"
    text = str(value).strip()
    if text in {"", "N/A", "nan", "None"}:
        return "N/A"
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return text


def _fmt_qty(volume: float) -> str:
    if volume == int(volume):
        return str(int(volume))
    return f"{volume:.8f}".rstrip("0").rstrip(".")


def _row_value(row, field: str, default="N/A"):
    if field not in row.index:
        return default
    return row[field]


def binance_usdt_symbol(ticker: str) -> str:
    symbol = ticker.strip().upper()
    if symbol.endswith("USDT"):
        return symbol
    return f"{symbol}USDT"


def parse_pair_args(argv: list[str]) -> PairConfig:
    usage = (
        "Usage: arbitrage.py <exchange_id> <symbol> <exchange_id> <symbol>\n"
        "  1 = Binance (quoted as <symbol>USDT), 2 = Futu\n"
        "  example: arbitrage.py 1 SPCXB 2 US.SPCX"
    )
    if len(argv) != 4:
        raise ValueError(usage)

    futu_code: str | None = None
    binance_ticker: str | None = None
    for i in (0, 2):
        raw_id = argv[i]
        symbol = argv[i + 1].strip()
        try:
            exchange_id = int(raw_id)
        except ValueError:
            raise ValueError(
                f"Exchange id must be 1 (Binance) or 2 (Futu), got {raw_id!r}.\n{usage}"
            ) from None
        if not symbol:
            raise ValueError(f"Symbol for exchange {exchange_id} is empty.\n{usage}")
        if exchange_id == EXCHANGE_BINANCE:
            if binance_ticker is not None:
                raise ValueError("Binance (1) was specified twice.")
            binance_ticker = symbol
        elif exchange_id == EXCHANGE_FUTU:
            if futu_code is not None:
                raise ValueError("Futu (2) was specified twice.")
            futu_code = symbol
        else:
            raise ValueError(
                f"Unknown exchange id {exchange_id}. Use 1=Binance, 2=Futu.\n{usage}"
            )
    if futu_code is None or binance_ticker is None:
        raise ValueError(f"Need both 1 <binance_ticker> and 2 <futu_code>.\n{usage}")
    return PairConfig(
        futu_code=futu_code,
        binance_symbol=binance_usdt_symbol(binance_ticker),
    )


def print_account_balance() -> None:
    trd_ctx = OpenSecTradeContext(
        filter_trdmarket=TrdMarket.NONE,
        host=HOST,
        port=PORT,
        security_firm=SecurityFirm.NONE,
    )
    try:
        ret, accounts = trd_ctx.get_acc_list()
        if ret != RET_OK:
            raise RuntimeError(f"get_acc_list failed: {accounts}")
        if accounts is None or getattr(accounts, "empty", True):
            raise RuntimeError("No trading accounts returned.")

        real_accounts = accounts[accounts["trd_env"] == TrdEnv.REAL]
        if "acc_status" in real_accounts.columns:
            active_real = real_accounts[real_accounts["acc_status"].astype(str) == "ACTIVE"]
            chosen = active_real if not active_real.empty else real_accounts
        else:
            chosen = real_accounts
        trd_env = TrdEnv.REAL
        if chosen.empty:
            chosen = accounts
            trd_env = TrdEnv.SIMULATE

        acc = chosen.iloc[0]
        acc_id = int(acc["acc_id"])
        ret, funds = trd_ctx.accinfo_query(
            trd_env=trd_env,
            acc_id=acc_id,
            refresh_cache=True,
            currency=Currency.HKD,
        )
        if ret != RET_OK:
            raise RuntimeError(f"accinfo_query failed: {funds}")
        if funds is None or getattr(funds, "empty", True):
            raise RuntimeError("No fund data returned.")

        row = funds.iloc[0]
        uni_card = _row_value(acc, "uni_card_num")
        acc_type = _row_value(acc, "acc_type")
        currency = _row_value(row, "currency", "HKD")
        log("Balance", f"Account: {uni_card}  ({trd_env} / {acc_type})")
        log("Balance", f"Currency: {currency}")
        log("Balance", f"Total assets: {_fmt_money(_row_value(row, 'total_assets'))}")
        log("Balance", f"Cash: {_fmt_money(_row_value(row, 'cash'))}")
        log("Balance", f"Market value: {_fmt_money(_row_value(row, 'market_val'))}")
        log("Balance", f"Buying power: {_fmt_money(_row_value(row, 'power'))}")
        log("Balance", f"HKD cash: {_fmt_money(_row_value(row, 'hk_cash'))}")
        log("Balance", f"USD cash: {_fmt_money(_row_value(row, 'us_cash'))}")
    finally:
        trd_ctx.close()


def print_config(pair: PairConfig) -> None:
    if FUTU_TAKER_FEE:
        futu_fee_text = f"taker {float(FUTU_TAKER_FEE) * 100:.4f}%"
    else:
        futu_fee_text = (
            f"US ${FUTU_COMMISSION_PER_SHARE}/sh min ${FUTU_COMMISSION_MIN:g} + "
            f"platform ${FUTU_PLATFORM_PER_SHARE}/sh min ${FUTU_PLATFORM_MIN:g}"
        )
    log("Config", f"Futu={pair.futu_code} Binance={pair.binance_symbol}")
    log("Config", f"Min profit={MIN_PROFIT_PCT:g}%  Trade qty={_fmt_qty(TRADE_QTY)}")
    log("Config", f"Binance taker={BINANCE_TAKER_FEE * 100:.4f}%  Futu {futu_fee_text}")
    log("Config", "Mode=SIMULATION (no live orders)")
    log("Config", f"Trade log={os.path.basename(trade_log_path(pair.futu_code))}")


def format_pct(pct: float) -> str:
    text = f"{pct:+.4f}%"
    if pct >= MIN_PROFIT_PCT:
        return f"{ANSI_YELLOW}{text}{ANSI_RESET}"
    return text


def ticker_from_futu_code(futu_code: str) -> str:
    return futu_code.split(".", 1)[-1].lower()


def trade_log_path(futu_code: str) -> str:
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        f"{ticker_from_futu_code(futu_code)}.log",
    )


@dataclass(frozen=True)
class TopOfBook:
    bid: float
    bid_qty: float
    ask: float
    ask_qty: float


@dataclass(frozen=True)
class Spread:
    qty: float
    buy_px: float
    sell_px: float
    net: float
    pct: float


def futu_fee_usd(price: float, qty: float) -> float:
    if FUTU_TAKER_FEE:
        return price * qty * float(FUTU_TAKER_FEE)
    commission = max(FUTU_COMMISSION_MIN, FUTU_COMMISSION_PER_SHARE * qty)
    platform = max(FUTU_PLATFORM_MIN, FUTU_PLATFORM_PER_SHARE * qty)
    return commission + platform


def binance_fee_usd(price: float, qty: float) -> float:
    return price * qty * BINANCE_TAKER_FEE


def simulate_leg(
    buy_ask: float,
    sell_bid: float,
    qty: float,
    buy_fee_usd: float,
    sell_fee_usd: float,
) -> tuple[float, float]:
    buy_cost = buy_ask * qty + buy_fee_usd
    sell_proceeds = sell_bid * qty - sell_fee_usd
    net = sell_proceeds - buy_cost
    pct = (net / buy_cost) * 100 if buy_cost else 0.0
    return net, pct


class ArbMonitor:
    """Log fee-adjusted BUY | SELL spreads when a venue quote changes."""

    def __init__(self, futu_code: str) -> None:
        self._lock = threading.Lock()
        self._books: dict[str, TopOfBook] = {}
        self._last_line: dict[str, str] = {}
        self._last_trade: dict[tuple[str, str], tuple] = {}
        self._fee_fn = {"Futu": futu_fee_usd, "Bina": binance_fee_usd}
        self._trade_log_path = trade_log_path(futu_code)

    def update(self, origin: str, book: TopOfBook) -> None:
        with self._lock:
            prev = self._books.get(origin)
            if prev == book:
                return
            self._books[origin] = book
            self._log_origin_locked(origin)

    def _spread(
        self,
        buy_name: str,
        sell_name: str,
        buy: TopOfBook,
        sell: TopOfBook,
    ) -> Spread | None:
        qty = min(TRADE_QTY, buy.ask_qty, sell.bid_qty)
        if qty <= 0:
            return None
        buy_fee = self._fee_fn[buy_name](buy.ask, qty)
        sell_fee = self._fee_fn[sell_name](sell.bid, qty)
        net, pct = simulate_leg(buy.ask, sell.bid, qty, buy_fee, sell_fee)
        return Spread(qty=qty, buy_px=buy.ask, sell_px=sell.bid, net=net, pct=pct)

    def _maybe_log_trade(self, buy_name: str, sell_name: str, spread: Spread | None) -> None:
        pair = (buy_name, sell_name)
        if spread is None or spread.pct < MIN_PROFIT_PCT:
            self._last_trade.pop(pair, None)
            return
        key = (
            round(spread.buy_px, 4),
            round(spread.sell_px, 4),
            round(spread.qty, 8),
            round(spread.pct, 4),
        )
        if self._last_trade.get(pair) == key:
            return
        self._last_trade[pair] = key
        detail = (
            f"BUY {buy_name} {spread.buy_px} / SELL {sell_name} {spread.sell_px} "
            f"qty={_fmt_qty(spread.qty)} net=${spread.net:.4f} {spread.pct:+.4f}%"
        )
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log("Trade", f"{ts} {detail}")
        try:
            with open(self._trade_log_path, "a", encoding="utf-8") as fh:
                fh.write(f"{ts} [Trade] {detail}\n")
        except OSError as exc:
            log("Error", f"trade log write failed: {exc}", error=True)

    def _log_origin_locked(self, origin: str) -> None:
        origin_book = self._books.get(origin)
        if origin_book is None:
            return
        others = [name for name in self._fee_fn if name != origin and name in self._books]
        if not others:
            return

        buy_parts: list[str] = []
        sell_parts: list[str] = []
        for other in others:
            other_book = self._books[other]
            buy_spread = self._spread(origin, other, origin_book, other_book)
            sell_spread = self._spread(other, origin, other_book, origin_book)
            buy_text = "n/a" if buy_spread is None else format_pct(buy_spread.pct)
            sell_text = "n/a" if sell_spread is None else format_pct(sell_spread.pct)
            buy_parts.append(f"{other} {buy_text}")
            sell_parts.append(f"{other} {sell_text}")
            self._maybe_log_trade(origin, other, buy_spread)
            self._maybe_log_trade(other, origin, sell_spread)

        buy_col = f"BUY v {buy_parts[0]}" + (
            (" " + " ".join(buy_parts[1:])) if len(buy_parts) > 1 else ""
        )
        sell_col = f"SELL v {sell_parts[0]}" + (
            (" " + " ".join(sell_parts[1:])) if len(sell_parts) > 1 else ""
        )
        line = f"{buy_col} | {sell_col}"
        if self._last_line.get(origin) == line:
            return
        self._last_line[origin] = line
        log(origin, line)


def _level(book_side: list | None) -> tuple[float, float] | None:
    if not book_side:
        return None
    level = book_side[0]
    return float(level[0]), float(level[1])


def top_of_book_from_futu(data: dict) -> TopOfBook | None:
    bid = _level(data.get("Bid"))
    ask = _level(data.get("Ask"))
    if bid is None or ask is None:
        return None
    return TopOfBook(bid=bid[0], bid_qty=bid[1], ask=ask[0], ask_qty=ask[1])


class FutuBookHandler(OrderBookHandlerBase):
    def __init__(self, monitor: ArbMonitor) -> None:
        super().__init__()
        self._monitor = monitor

    def apply(self, data: dict) -> None:
        book = top_of_book_from_futu(data)
        if book is None:
            return
        self._monitor.update("Futu", book)

    def on_recv_rsp(self, rsp_pb):
        ret_code, data = super().on_recv_rsp(rsp_pb)
        if ret_code != RET_OK:
            log("Error", f"Futu order book: {data}", error=True)
            return RET_ERROR, data
        self.apply(data)
        return RET_OK, data


class BinanceBookStream:
    def __init__(self, monitor: ArbMonitor, symbol: str) -> None:
        self._monitor = monitor
        self._ws: WebSocketApp | None = None
        self._symbol = symbol
        self._ws_url = f"wss://stream.binance.com:9443/ws/{symbol.lower()}@bookTicker"
        self._rest_url = (
            f"https://api.binance.com/api/v3/ticker/bookTicker?symbol={symbol}"
        )

    def _emit(self, book: TopOfBook) -> None:
        self._monitor.update("Bina", book)

    def print_snapshot(self) -> None:
        try:
            with urllib.request.urlopen(self._rest_url, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
            log("Error", f"Binance snapshot failed: {exc}", error=True)
            return
        try:
            book = TopOfBook(
                bid=float(data["bidPrice"]),
                bid_qty=float(data["bidQty"]),
                ask=float(data["askPrice"]),
                ask_qty=float(data["askQty"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            log("Error", f"Binance snapshot parse failed: {exc}", error=True)
            return
        self._emit(book)

    def _on_message(self, _ws, message: str) -> None:
        try:
            data = json.loads(message)
            book = TopOfBook(
                bid=float(data["b"]),
                bid_qty=float(data["B"]),
                ask=float(data["a"]),
                ask_qty=float(data["A"]),
            )
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return
        self._emit(book)

    def _on_error(self, _ws, error) -> None:
        if _stop_event.is_set():
            return
        log("Error", f"Binance websocket: {error}", error=True)

    def _on_close(self, _ws, _status, _msg) -> None:
        if _stop_event.is_set():
            return
        log("Error", "Binance websocket closed; reconnecting...", error=True)

    def run_forever(self) -> None:
        while not _stop_event.is_set():
            self._ws = WebSocketApp(
                self._ws_url,
                on_message=self._on_message,
                on_error=self._on_error,
                on_close=self._on_close,
            )
            self._ws.run_forever(ping_interval=20, ping_timeout=10)
            if _stop_event.is_set():
                break
            time.sleep(2)

    def stop(self) -> None:
        if self._ws is not None:
            self._ws.close()


def stream_best_asks(pair: PairConfig) -> None:
    ensure_opend_running(HOST, PORT)
    print_account_balance()
    print_config(pair)

    monitor = ArbMonitor(pair.futu_code)
    binance = BinanceBookStream(monitor, pair.binance_symbol)
    binance.print_snapshot()
    binance_thread = threading.Thread(
        target=binance.run_forever,
        name="binance-bookticker",
        daemon=True,
    )
    binance_thread.start()

    quote_ctx = OpenQuoteContext(host=HOST, port=PORT)
    try:
        handler = FutuBookHandler(monitor)
        quote_ctx.set_handler(handler)
        ret, err = quote_ctx.subscribe([pair.futu_code], [SubType.ORDER_BOOK])
        if ret != RET_OK:
            raise RuntimeError(f"subscribe failed: {err}")

        ret, data = quote_ctx.get_order_book(pair.futu_code, num=1)
        if ret == RET_OK:
            handler.apply(data)
        else:
            log(
                "Error",
                f"initial Futu order book for {pair.futu_code} failed: {data}",
                error=True,
            )

        elapsed_minutes = 0
        next_beat = time.monotonic() + HEARTBEAT_INTERVAL_SEC
        while not _stop_event.is_set():
            time.sleep(1)
            now = time.monotonic()
            if now >= next_beat:
                elapsed_minutes += 5
                log("Beat", f"{elapsed_minutes} minutes elapsed")
                next_beat += HEARTBEAT_INTERVAL_SEC
    except KeyboardInterrupt:
        log("Stop", "Stopped.")
    finally:
        _stop_event.set()
        binance.stop()
        quote_ctx.close()


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    try:
        pair = parse_pair_args(sys.argv[1:] if argv is None else argv)
        stream_best_asks(pair)
    except Exception as exc:
        log("Error", str(exc), error=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
