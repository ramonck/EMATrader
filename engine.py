"""Market data and the shared 15-minute EMA strategy."""

import asyncio
import json
import re
import time
from dataclasses import asdict, dataclass, replace
from itertools import groupby
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import broker
from reversal import reversal_signals
from storage import account_lock, data_root, read, write

STEP = 900_000
RETRY = 120
NORMAL_REFRESH = 300


def get(url, query=None):
    headers = {"User-Agent": "EMA-Trader/1.0"}
    request = Request(url + ("?" + urlencode(query) if query else ""), headers=headers)
    max_bytes = 8 * 1024 * 1024
    with urlopen(request, timeout=15) as response:
        body = response.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise ValueError("A resposta excedeu o tamanho esperado.")
    data = json.loads(body)
    if isinstance(data, dict) and data.get("code", 200) != 200:
        raise ValueError(data.get("message", "A consulta foi rejeitada."))
    return data


def now_ms():
    return time.time_ns() // 1_000_000


def symbol_key(symbol):
    if not re.fullmatch(r"[A-Z0-9_-]{1,32}", symbol):
        raise ValueError("Símbolo inválido.")
    return symbol


def shared_fetch(path, loader, lifetime):
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 16
    while True:
        cached = read(path, {})
        if time.time() - cached.get("at", 0) < lifetime:
            return cached["data"]
        lock = account_lock(path.with_suffix(".lock"))
        try:
            lock.__enter__()
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.15)
            continue
        try:
            cached = read(path, {})
            if time.time() - cached.get("at", 0) < lifetime:
                return cached["data"]
            data = loader()
            write(path, {"at": time.time(), "data": data})
            return data
        finally:
            lock.__exit__(None, None, None)


def markets(network="mainnet"):
    name = "catalog.json" if network == "mainnet" else f"catalog-{network}.json"
    path = data_root() / name
    cached = read(path, {})

    def load():
        return get(broker.NETWORKS[network] + "/api/v1/orderBookDetails")["order_book_details"]

    try:
        items = shared_fetch(path, load, 7 * 86400 if cached.get("data") else RETRY)
    except (OSError, ValueError):
        items = cached.get("data", [])
    return {row["symbol"]: row["market_id"] for row in items
            if row["market_type"] == "perp" and row["status"] == "active"
            and re.fullmatch(r"[A-Z0-9_-]{1,32}", row["symbol"])}


@dataclass(frozen=True)
class Candle:
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class Signal:
    time: int
    upper: float
    lower: float
    upper_change: float
    lower_change: float
    band: int
    side: int
    action: str
    short_exit_confirmed: bool = False
    allow_open: bool = True
    deferred_from: int | None = None


def hourly_trend(candles):
    hour = 4 * STEP
    hourly = []
    for slot, group in groupby(candles, lambda candle: (candle.time - 1) // hour):
        rows = list(group)
        close_time = (slot + 1) * hour
        if [row.time for row in rows] == list(range(close_time - 3 * STEP, close_time + STEP, STEP)):
            hourly.append(Candle(close_time, rows[0].open, max(row.high for row in rows),
                                 min(row.low for row in rows), rows[-1].close, sum(row.volume for row in rows)))
    return {point.time: point.side for point in ema_scalping(hourly)}


def ema_scalping(candles, confirmation_bars=1, require_market_close=False, *, trend_confirm_short_exit=False):
    points = []
    bands = []
    side = 0
    previous_band = streak = 0
    previous_open = previous_close = None
    upper = lower = None
    hour = 4 * STEP
    hourly_side = hourly_trend(candles) if trend_confirm_short_exit else {}
    for candle in candles:
        close = (candle.open + candle.high + candle.low + candle.close) / 4
        opening = (candle.open + candle.close) / 2 if previous_open is None else (previous_open + previous_close) / 2
        previous_open, previous_close = opening, close
        high, low = max(candle.high, opening, close), min(candle.low, opening, close)
        upper = high if upper is None else upper + (high - upper) / 11
        lower = low if lower is None else lower + (low - lower) / 11
        bands.append((upper, lower))
        if len(bands) <= 22:
            continue
        up, down = upper - bands[-23][0], lower - bands[-23][1]
        band = 1 if close > upper and up > 0 and down > 0 else -1 if close < lower and up < 0 and down < 0 else 0
        if require_market_close and (band > 0 and candle.close <= upper or band < 0 and candle.close >= lower):
            band = 0
        confirmed = (band > 0 and hourly_side.get(candle.time // hour * hour) == 1
                     and candle.close > max(upper, candle.open))
        if trend_confirm_short_exit and side < 0 and band > 0 and not confirmed:
            band = 0
        streak = streak + 1 if band and band == previous_band else 1
        previous_band = band
        action = ""
        if band and band != side and streak >= confirmation_bars:
            action = ("FS / AL" if side < 0 else "AL") if band > 0 else ("FL / AS" if side > 0 else "AS")
            side = band
        points.append(Signal(candle.time, upper, lower, up, down, band, side, action, confirmed))
    return points


def defer_conflicting_entries(candles, points):
    """Keep EMA exits and wait out a fresh, confirmed opposing reversal before entering."""
    reversals = dict(reversal_signals(candles, STEP))
    recent = [None, None]
    deferred_from = eligible_at = None
    for point in points:
        for j, confirmed in enumerate(reversals.get(point.time, ())):
            if confirmed:
                recent[j] = point.time
        if point.action:
            opposite_at = recent[point.side > 0]
            deferred_from = eligible_at = None
            if opposite_at is not None and point.time - opposite_at < 5 * STEP:
                deferred_from, eligible_at = point.time, opposite_at + 5 * STEP
                yield replace(point, action="FS" if point.side > 0 else "FL", allow_open=False)
                continue
        elif eligible_at is not None and point.time >= eligible_at:
            origin = deferred_from
            deferred_from = eligible_at = None
            if point.band == point.side:
                yield replace(point, action="AL" if point.side > 0 else "AS", deferred_from=origin)
                continue
        yield point


def candles_for(symbol, interval=15, network="mainnet"):
    symbol_key(symbol)
    close_step = interval * 60_000
    path = data_root() / "quotes" / f"lighter-{network}-{symbol}-{interval}.json"

    def load():
        limit = now_ms()
        market_id = markets(network).get(symbol)
        if market_id is None:
            raise ValueError(f"{symbol}: mercado indisponível no catálogo da Lighter.")
        response = get(broker.NETWORKS[network] + "/api/v1/candles", {
            "market_id": market_id, "resolution": f"{interval}m", "count_back": 500,
            "start_timestamp": limit - 500 * close_step, "end_timestamp": limit, "set_timestamp_to_end": "false",
        })
        ready = {}
        for row in response["c"]:
            stamp = int(row["t"])
            end = (stamp * 1000 if stamp < 100_000_000_000 else stamp) + close_step
            prices = [float(row.get(key, 0)) for key in ("o", "h", "l", "c")]
            if end <= limit and min(prices) > 0 and prices[1] >= max(prices[0], prices[3]) and prices[2] <= min(prices[0], prices[3]):
                ready[end] = asdict(Candle(end, *prices, float(row.get("v", 0))))
        return [ready[stamp] for stamp in sorted(ready)]

    data = shared_fetch(path, load, 15)
    return [Candle(**row) for row in data]


def account_positions(network, index):
    data = get(broker.NETWORKS[network] + "/api/v1/account",
               {"by": "index", "value": index, "active_only": "true"})
    account = next(row for row in data["accounts"] if int(row["index"]) == index)
    fields = ("symbol", "position", "sign", "avg_entry_price", "unrealized_pnl")
    return [{field: row[field] for field in fields} for row in account["positions"] if float(row["position"])]


def protected_request(config, **changes):
    return asyncio.run(asyncio.wait_for(broker.main({**config, **changes}), timeout=120))


def take_signal(points, cursor):
    """After an outage, use the latest confirmed rotation. Grey preserves its direction."""
    latest = next((point for point in reversed(points) if point.time > cursor and point.action), None)
    if latest and latest.deferred_from is not None and latest.deferred_from > cursor:
        return next((point for point in points if point.time == latest.deferred_from and not point.allow_open), None)
    return latest


class Monitor:
    def __init__(self):
        self.managed = None
        self.cursor = 0
        self.account = None
        self.position_rows = []
        self.closed_at = 0
        self.last_action = None
        self.return_at = 0
        self.trade_error = ""
        self.entry_retry = None
        self.entry_retry_at = 0
        self.recovery = None
        self.recovery_pending = False
        self.market_state = {}
        self.market_state_network = None

    @property
    def market_network(self):
        return self.account[0] if self.account else "mainnet"

    def arm(self, config, on_ready=None):
        fields = ("network", "account", "symbol")
        if self.managed and any(config[field] != self.managed[field] for field in fields):
            raise ValueError("Desative a automação atual antes de trocar de conta, rede ou ativo.")
        result = protected_request(config, command="arm")
        if on_ready is not None:
            on_ready()
        self.managed = config.copy()
        self.recovery = self.managed
        self.account = config["network"], config["account"]
        self.position_rows = result.get("positions", [])
        self.closed_at = now_ms()
        self.cursor = now_ms()
        self.trade_error = ""
        self.entry_retry = None

    def snapshot(self, selected):
        self.last_action = None
        errors = []
        managed = self.managed
        network = self.market_network
        if network != self.market_state_network:
            self.market_state = {}
            self.market_state_network = network
        watched = {selected} | ({managed["symbol"]} if managed else set())
        results = {}
        for symbol in watched:
            try:
                candles = candles_for(symbol, network=network)
                points = list(defer_conflicting_entries(candles, ema_scalping(candles, trend_confirm_short_exit=True)))
                if not points or now_ms() - points[-1].time > 2 * STEP:
                    raise ValueError("Candles fechados desatualizados.")
                results[symbol] = candles, points
            except (OSError, ValueError) as error:
                errors.append(f"{symbol}: {error}")
        self.market_state = {symbol: data for symbol, data in self.market_state.items() if symbol in watched}
        self.market_state.update({symbol: (candles[-24:], points[-1])
                                  for symbol, (candles, points) in results.items()})
        orders = []
        self.recovery_pending = False
        if self.recovery and not managed:
            try:
                self.recovery_pending = bool(broker.saved_close(self.recovery))
                if self.recovery_pending:
                    result = protected_request(self.recovery, command="resume_close")
                    orders = [result] if result.get("action") else []
                    self.recovery_pending = bool(broker.saved_close(self.recovery))
                    self.trade_error = broker.CLOSE_PENDING if self.recovery_pending else ""
            except Exception as error:
                self.trade_error = str(error)
                if str(error) == broker.CLOSE_CHANGED:
                    self.recovery = None
                    self.recovery_pending = False
        if managed:
            points = results.get(managed["symbol"], (None, []))[1]
            signal = take_signal(points, self.cursor)
            if signal or (points and self.entry_retry and points[-1].side != self.entry_retry.side):
                self.entry_retry = None
            if not signal and points and self.entry_retry and now_ms() >= self.entry_retry_at:
                signal = self.entry_retry
            if signal or managed.get("drawdown"):
                try:
                    if signal:
                        result = protected_request(managed, command="rotate", candle=signal.time,
                                                   direction=signal.side, trigger="EMA 15m",
                                                   short_exit_confirmed=signal.short_exit_confirmed,
                                                   allow_open=signal.allow_open,
                                                   only_open=signal.deferred_from is not None,
                                                   retry_entry=(signal is self.entry_retry))
                        self.cursor = signal.time
                        self.entry_retry = signal if result.get("retry_entry") else None
                        if self.entry_retry:
                            self.entry_retry_at = now_ms() + RETRY * 1000
                    else:
                        result = protected_request(managed, command="risk")
                    orders = result["actions"]
                    if result["paused"]:
                        self.managed = None
                        self.entry_retry = None
                        self.trade_error = result.get("reason") or "Execução pausada. Confira posição e diário."
                except Exception as error:
                    self.managed = None
                    self.entry_retry = None
                    self.trade_error = str(error)
            if not self.managed and self.recovery:
                try:
                    self.recovery_pending = bool(broker.saved_close(self.recovery))
                except (OSError, ValueError) as error:
                    self.trade_error = str(error)
        if self.account:
            try:
                self.position_rows = account_positions(*self.account)
                self.closed_at = now_ms()
            except (OSError, ValueError, StopIteration) as error:
                errors.append(f"Conta: {error}")
        if selected in results:
            candles, points = results[selected]
            latest = points[-1]
            self.last_action = latest
            path = data_root() / "history" / f"lighter-{network}-{selected}.json"
            record = {"at": now_ms(), "close": candles[-1].close, "signal": asdict(latest)}
            write(path, record)
        else:
            candles, points = [], []
        return candles, points, orders, errors
