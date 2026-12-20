
#!/usr/bin/env python3
# RADAR MULTI X SUPREME
# Monitoring and Telegram alerts only.
# NO TRADE EXECUTION.

import os
import time
import math
import asyncio
import logging
import sqlite3
import statistics

import aiohttp
import ccxt.async_support as ccxt


# ================ CONFIGURATION ================

APP_NAME = "RADAR MULTI X SUPREME"

EXCHANGE_IDS = [
    x.strip().lower()
    for x in os.getenv(
        "RADAR_EXCHANGES",
        "bybit,okx,binanceusdm"
    ).split(",")
    if x.strip()
]

TIMEFRAME = os.getenv("TIMEFRAME", "15m")

MAX_SYMBOLS = int(os.getenv("MAX_SYMBOLS", "40"))
MIN_VOLUME_USD = float(
    os.getenv("MIN_VOLUME_USD", "30000000")
)

MIN_SCORE = float(os.getenv("MIN_SCORE", "85"))
MIN_COVERAGE = float(os.getenv("MIN_COVERAGE", "0.70"))
MIN_EXCHANGES = int(
    os.getenv("MIN_EXCHANGES_CONFIRM", "2")
)

COOLDOWN_SEC = int(os.getenv("COOLDOWN_SEC", "1800"))
MAX_ALERTS = int(
    os.getenv("MAX_ALERTS_PER_CYCLE", "5")
)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

DB_PATH = "radar_state.sqlite3"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("RADAR")


# ================ DATABASE ================

def init_db():
    with sqlite3.connect(DB_PATH) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS alerts (
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                sent_at INTEGER NOT NULL,
                PRIMARY KEY(symbol, direction)
            )
        """)


def is_cooldown(symbol, direction):
    with sqlite3.connect(DB_PATH) as con:
        row = con.execute(
            """
            SELECT sent_at
            FROM alerts
            WHERE symbol=? AND direction=?
            """,
            (symbol, direction)
        ).fetchone()

    if not row:
        return False

    return time.time() - row[0] < COOLDOWN_SEC


def save_alert(symbol, direction):
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            """
            INSERT INTO alerts(symbol,direction,sent_at)
            VALUES(?,?,?)
            ON CONFLICT(symbol,direction)
            DO UPDATE SET sent_at=excluded.sent_at
            """,
            (symbol, direction, int(time.time()))
        )


# ================ INDICATORS ================

def ema(values, period):
    if len(values) < period:
        return None

    result = sum(values[:period]) / period
    alpha = 2.0 / (period + 1)

    for value in values[period:]:
        result = value * alpha + result * (1 - alpha)

    return result


def calculate_rsi(values, period=14):
    if len(values) < period + 1:
        return None

    changes = [
        values[i] - values[i - 1]
        for i in range(len(values) - period, len(values))
    ]

    gains = [max(x, 0) for x in changes]
    losses = [max(-x, 0) for x in changes]

    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0

    rs = avg_gain / avg_loss

    return 100 - (100 / (1 + rs))


def calculate_macd(values):
    if len(values) < 35:
        return None

    macd_values = []

    for i in range(26, len(values) + 1):
        fast = ema(values[:i], 12)
        slow = ema(values[:i], 26)

        if fast is not None and slow is not None:
            macd_values.append(fast - slow)

    if len(macd_values) < 9:
        return None

    signal = ema(macd_values, 9)

    if signal is None:
        return None

    return macd_values[-1] - signal


def calculate_volume_ratio(volumes):
    if len(volumes) < 21:
        return None

    average = statistics.mean(volumes[-21:-1])

    if average <= 0:
        return None

    return volumes[-1] / average


def calculate_atr_percent(candles, period=14):
    if len(candles) < period + 1:
        return None

    ranges = []

    for previous, current in zip(
        candles[-period-1:-1],
        candles[-period:]
    ):
        high = float(current[2])
        low = float(current[3])
        previous_close = float(previous[4])

        ranges.append(
            max(
                high - low,
                abs(high - previous_close),
                abs(low - previous_close)
            )
        )

    close = float(candles[-1][4])

    if close <= 0:
        return None

    return statistics.mean(ranges) / close * 100


def calculate_bb_width(values, period=20):
    if len(values) < period:
        return None

    sample = values[-period:]
    middle = statistics.mean(sample)

    if middle <= 0:
        return None

    deviation = statistics.pstdev(sample)

    upper = middle + 2 * deviation
    lower = middle - 2 * deviation

    return (upper - lower) / middle


def calculate_cvd(trades):
    buy_volume = 0.0
    sell_volume = 0.0

    large_buy = 0.0
    large_sell = 0.0

    notionals = []

    for trade in trades:
        try:
            price = float(trade.get("price") or 0)
            amount = float(trade.get("amount") or 0)
            value = price * amount

            if value > 0:
                notionals.append(value)

        except (TypeError, ValueError):
            continue

    median_value = (
        statistics.median(notionals)
        if notionals else 0
    )

    large_threshold = max(50000.0, median_value * 10)

    for trade in trades:
        try:
            price = float(trade.get("price") or 0)
            amount = float(trade.get("amount") or 0)
            value = price * amount
        except (TypeError, ValueError):
            continue

        side = (trade.get("side") or "").lower()

        if value <= 0:
            continue

        if side == "buy":
            buy_volume += value

            if value >= large_threshold:
                large_buy += value

        elif side == "sell":
            sell_volume += value

            if value >= large_threshold:
                large_sell += value

    return (
        buy_volume - sell_volume,
        large_buy - large_sell
    )


# ================ EXCHANGE CONFIGURATION ================

EXCHANGE_OPTIONS = {
    "bybit": {
        "enableRateLimit": True,
        "options": {
            "defaultType": "swap"
        }
    },
    "okx": {
        "enableRateLimit": True,
        "options": {
            "defaultType": "swap"
        }
    },
    "binanceusdm": {
        "enableRateLimit": True
    }
}


def valid_market(market):
    return (
        market.get("active", True)
        and market.get("swap")
        and market.get("linear")
        and market.get("quote") in ("USDT", "USDC")
        and market.get("settle") in ("USDT", "USDC")
    )

# ================ MARKET UNIVERSE ================

async def connect_exchanges():
    exchanges = {}

    for name in EXCHANGE_IDS:
        try:
            exchange_class = getattr(ccxt, name)

            exchange = exchange_class(
                EXCHANGE_OPTIONS.get(
                    name,
                    {"enableRateLimit": True}
                )
            )

            exchange.timeout = 20000
            await exchange.load_markets()

            exchanges[name] = exchange
            log.info("Connected: %s", name)

        except Exception as exc:
            log.warning(
                "Exchange unavailable %s: %s",
                name,
                exc
            )

    return exchanges


def get_quote_volume(ticker):
    try:
        value = ticker.get("quoteVolume")

        if value is not None and float(value) > 0:
            return float(value)

        base_volume = ticker.get("baseVolume")
        last_price = ticker.get("last")

        if base_volume and last_price:
            return float(base_volume) * float(last_price)

    except (TypeError, ValueError):
        pass

    return 0.0


async def get_universe(exchanges):
    volumes = {}

    for name, exchange in exchanges.items():
        try:
            tickers = await exchange.fetch_tickers()

            for symbol, market in exchange.markets.items():
                if not valid_market(market):
                    continue

                base = market.get("base")

                ticker = tickers.get(symbol)

                if not base or not ticker:
                    continue

                volume = get_quote_volume(ticker)

                if volume < MIN_VOLUME_USD:
                    continue

                base = base.upper()

                if base not in volumes:
                    volumes[base] = {}

                volumes[base][name] = max(
                    volumes[base].get(name, 0),
                    volume
                )

        except Exception as exc:
            log.warning(
                "Universe error %s: %s",
                name,
                exc
            )

    ranked = sorted(
        (
            (base, sum(venue.values()))
            for base, venue in volumes.items()
        ),
        key=lambda item: item[1],
        reverse=True
    )

    return [
        base for base, _ in ranked[:MAX_SYMBOLS]
    ]


def find_symbol(exchange, base):
    candidates = []

    for symbol, market in exchange.markets.items():
        if not valid_market(market):
            continue

        if market.get("base", "").upper() == base.upper():
            candidates.append(symbol)

    if not candidates:
        return None

    candidates.sort(
        key=lambda symbol: (
            exchange.markets[symbol].get("quote") == "USDT",
            exchange.markets[symbol].get("settle") == "USDT"
        ),
        reverse=True
    )

    return candidates[0]


# ================ ORDER BOOK ================

def calculate_orderbook_metrics(orderbook):
    bids = orderbook.get("bids") or []
    asks = orderbook.get("asks") or []

    if not bids or not asks:
        return None, None

    try:
        bid = float(bids[0][0])
        ask = float(asks[0][0])

        if bid <= 0 or ask <= 0:
            return None, None

        midpoint = (bid + ask) / 2

        spread = (
            (ask - bid) / midpoint
        ) * 100

        bid_value = sum(
            float(p) * float(a)
            for p, a in bids[:20]
        )

        ask_value = sum(
            float(p) * float(a)
            for p, a in asks[:20]
        )

        total = bid_value + ask_value

        if total <= 0:
            return None, spread

        imbalance = (
            (bid_value - ask_value) / total
        )

        return imbalance, spread

    except (TypeError, ValueError, IndexError):
        return None, None


# ================ TIMEFRAME ================

def timeframe_to_ms(timeframe):
    units = {
        "m": 60000,
        "h": 3600000,
        "d": 86400000
    }

    try:
        amount = int(timeframe[:-1])
        unit = timeframe[-1]

        return amount * units[unit]

    except (ValueError, KeyError, IndexError):
        raise ValueError(
            f"Unsupported timeframe: {timeframe}"
        )


# ================ EXCHANGE ANALYSIS ================

async def analyze_exchange(name, exchange, base):
    symbol = find_symbol(exchange, base)

    if not symbol:
        return None

    result = {
        "exchange": name,
        "symbol": symbol,
        "quote": exchange.markets[symbol].get("quote"),
        "price": None,
        "ema7": None,
        "ema25": None,
        "ema99": None,
        "rsi": None,
        "macd": None,
        "volume_ratio": None,
        "atr_pct": None,
        "bb_width": None,
        "cvd": None,
        "large_delta": None,
        "book_imbalance": None,
        "spread_pct": None,
        "features": 0
    }

    try:
        ticker = await exchange.fetch_ticker(symbol)
        last = ticker.get("last")

        if last is not None and float(last) > 0:
            result["price"] = float(last)

    except Exception as exc:
        log.debug("Ticker %s %s: %s", name, base, exc)

    try:
        candles = await exchange.fetch_ohlcv(
            symbol,
            timeframe=TIMEFRAME,
            limit=150
        )

        now_ms = exchange.milliseconds()
        duration_ms = timeframe_to_ms(TIMEFRAME)

        candles = [
            candle for candle in candles
            if int(candle[0]) + duration_ms <= now_ms
        ]

        if len(candles) >= 100:
            closes = [
                float(c[4]) for c in candles
            ]

            volumes = [
                float(c[5]) for c in candles
            ]

            result["ema7"] = ema(closes, 7)
            result["ema25"] = ema(closes, 25)
            result["ema99"] = ema(closes, 99)
            result["rsi"] = calculate_rsi(closes)
            result["macd"] = calculate_macd(closes)

            result["volume_ratio"] = (
                calculate_volume_ratio(volumes)
            )

            result["atr_pct"] = (
                calculate_atr_percent(candles)
            )

            result["bb_width"] = (
                calculate_bb_width(closes)
            )

    except Exception as exc:
        log.debug("OHLCV %s %s: %s", name, base, exc)

    try:
        trades = await exchange.fetch_trades(
            symbol,
            limit=200
        )

        if trades:
            cvd, large_delta = calculate_cvd(trades)

            result["cvd"] = cvd
            result["large_delta"] = large_delta

    except Exception as exc:
        log.debug("Trades %s %s: %s", name, base, exc)

    try:
        orderbook = await exchange.fetch_order_book(
            symbol,
            limit=20
        )

        imbalance, spread = calculate_orderbook_metrics(
            orderbook
        )

        result["book_imbalance"] = imbalance
        result["spread_pct"] = spread

    except Exception as exc:
        log.debug("Order book %s %s: %s", name, base, exc)

    fields = (
        "ema7", "ema25", "ema99",
        "rsi", "macd", "volume_ratio",
        "atr_pct", "bb_width", "cvd",
        "large_delta", "book_imbalance",
        "spread_pct"
    )

    result["features"] = sum(
        result[field] is not None
        for field in fields
    )

    return result

# ================ SIGNAL SCORING ================

def score_direction(rows, direction):
    if direction not in ("LONG", "SHORT"):
        return None

    is_long = direction == "LONG"

    valid_rows = [
        row for row in rows
        if row.get("price") is not None
        and row.get("features", 0) >= 7
    ]

    if not valid_rows:
        return None

    weights = {
        "trend": 20,
        "rsi": 10,
        "macd": 10,
        "volume": 15,
        "cvd": 15,
        "large_delta": 10,
        "book": 15,
        "spread": 5
    }

    venue_scores = []
    confirmations = 0
    total_available = 0
    total_expected = 0

    for row in valid_rows:
        score = 0.0
        available_weight = 0.0

        total_expected += len(weights)

        def evaluate(key, value, condition):
            nonlocal score, available_weight

            if value is None:
                return

            available_weight += weights[key]

            if condition(value):
                score += weights[key]

        ema7 = row.get("ema7")
        ema25 = row.get("ema25")
        ema99 = row.get("ema99")

        if all(v is not None for v in (ema7, ema25, ema99)):
            available_weight += weights["trend"]

            trend_ok = (
                ema7 > ema25 > ema99
                if is_long
                else ema7 < ema25 < ema99
            )

            if trend_ok:
                score += weights["trend"]

        evaluate(
            "rsi",
            row.get("rsi"),
            lambda v: 50 <= v <= 68
            if is_long else 32 <= v <= 50
        )

        evaluate(
            "macd",
            row.get("macd"),
            lambda v: v > 0 if is_long else v < 0
        )

        evaluate(
            "volume",
            row.get("volume_ratio"),
            lambda v: v >= 1.5
        )

        evaluate(
            "cvd",
            row.get("cvd"),
            lambda v: v > 0 if is_long else v < 0
        )

        evaluate(
            "large_delta",
            row.get("large_delta"),
            lambda v: v > 0 if is_long else v < 0
        )

        imbalance = row.get("book_imbalance")

        evaluate(
            "book",
            imbalance,
            lambda v: v >= 0.15
            if is_long else v <= -0.15
        )

        evaluate(
            "spread",
            row.get("spread_pct"),
            lambda v: 0 <= v <= 0.25
        )

        if available_weight > 0:
            venue_scores.append(
                score / available_weight * 100
            )

        cvd = row.get("cvd")

        cvd_support = (
            cvd is not None
            and (cvd > 0 if is_long else cvd < 0)
        )

        book_support = (
            imbalance is not None
            and (
                imbalance >= 0.15
                if is_long else imbalance <= -0.15
            )
        )

        if cvd_support or book_support:
            confirmations += 1

        available_count = sum(
            row.get(field) is not None
            for field in (
                "ema7", "ema25", "ema99",
                "rsi", "macd", "volume_ratio",
                "cvd", "large_delta",
                "book_imbalance", "spread_pct"
            )
        )

        total_available += available_count

    if not venue_scores:
        return None

    coverage = (
        total_available / total_expected
        if total_expected else 0
    )

    return {
        "direction": direction,
        "score": round(statistics.mean(venue_scores), 1),
        "coverage": round(coverage, 2),
        "venues": len(valid_rows),
        "confirmations": confirmations,
        "rows": valid_rows
    }


# ================ CROSS EXCHANGE VALIDATION ================

def price_dispersion_pct(rows):
    prices = [
        float(row["price"])
        for row in rows
        if row.get("price") and row["price"] > 0
    ]

    if len(prices) < 2:
        return None

    midpoint = statistics.mean(prices)

    return (
        (max(prices) - min(prices)) / midpoint
    ) * 100


def validate_signal(signal):
    if not signal:
        return False, "بيانات غير كافية"

    if signal["score"] < MIN_SCORE:
        return False, "الدرجة أقل من الحد المطلوب"

    if signal["coverage"] < MIN_COVERAGE:
        return False, "تغطية المؤشرات غير كافية"

    if signal["venues"] < MIN_EXCHANGES:
        return False, "عدد المنصات غير كافٍ"

    if signal["confirmations"] < MIN_EXCHANGES:
        return False, "التأكيد بين المنصات غير كافٍ"

    dispersion = price_dispersion_pct(signal["rows"])

    if dispersion is None or dispersion > 1.0:
        return False, "تباعد الأسعار غير مقبول"

    return True, "مقبول"


# ================ ARABIC TELEGRAM MESSAGE ================

def build_message(base, signal):
    direction = signal["direction"]

    direction_ar = (
        "شراء محتمل LONG"
        if direction == "LONG"
        else "بيع محتمل SHORT"
    )

    rows = signal["rows"]

    prices = [
        row["price"]
        for row in rows
        if row.get("price") is not None
    ]

    average_price = statistics.mean(prices)
    dispersion = price_dispersion_pct(rows)

    venues = ", ".join(
        row["exchange"] for row in rows
    )

    quotes = "/".join(sorted(set(
        row.get("quote", "USD")
        for row in rows
    )))

    reasons = []

    for row in rows:
        cvd = row.get("cvd")
        book = row.get("book_imbalance")

        if (
            cvd is not None
            and (cvd > 0 if direction == "LONG" else cvd < 0)
        ):
            reasons.append(
                f"{row['exchange']}: تدفق صفقات مؤيد"
            )

        elif (
            book is not None
            and (
                book >= 0.15
                if direction == "LONG"
                else book <= -0.15
            )
        ):
            reasons.append(
                f"{row['exchange']}: دفتر أوامر مؤيد"
            )

    return (
        f"🚨 RADAR MULTI X SUPREME\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🪙 العملة: {base}/{quotes}\n"
        f"📊 الاتجاه: {direction_ar}\n"
        f"⭐ الدرجة: {signal['score']}/100\n"
        f"📈 التغطية: {signal['coverage'] * 100:.0f}%\n"
        f"💰 متوسط السعر: {average_price:.8g}\n"
        f"🔀 تباعد الأسعار: {dispersion:.3f}%\n"
        f"🏦 المنصات: {venues}\n"
        f"✅ التأكيدات: {signal['confirmations']}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"أسباب التأييد:\n"
        f"{chr(10).join(reasons[:5]) or 'لا يوجد'}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ الدرجة ليست احتمال ربح.\n"
        f"⚠️ الصفقات الكبيرة ليست إثبات هوية الحيتان.\n"
        f"⚠️ لا يوجد قياس تاريخي لـ OI وFunding حالياً.\n"
        f"⚠️ مراقبة فقط، دون تنفيذ صفقات."
    )


# ================ TELEGRAM ================

async def send_telegram(session, message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram secrets missing")
        print(message)
        return False

    url = (
        "https://api.telegram.org/"
        f"bot{TELEGRAM_TOKEN}/sendMessage"
    )

    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "disable_web_page_preview": True
    }

    try:
        async with session.post(
            url,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=20)
        ) as response:

            data = await response.json(
                content_type=None
            )

            if response.status == 200 and data.get("ok"):
                return True

            log.error("Telegram error: %s", data)
            return False

    except Exception as exc:
        log.error("Telegram send failed: %s", exc)
        return False


# ================ MAIN SCANNER ================

async def main():
    init_db()

    exchanges = {}

    async with aiohttp.ClientSession() as session:
        try:
            exchanges = await connect_exchanges()

            if not exchanges:
                log.error("No exchanges available")
                return

            universe = await get_universe(exchanges)

            log.info(
                "Starting scan: %d symbols",
                len(universe)
            )

            alerts_sent = 0

            for index, base in enumerate(universe, 1):
                if alerts_sent >= MAX_ALERTS:
                    break

                log.info(
                    "Scanning %d/%d: %s",
                    index,
                    len(universe),
                    base
                )

                tasks = [
                    analyze_exchange(name, exchange, base)
                    for name, exchange in exchanges.items()
                ]

                results = await asyncio.gather(
                    *tasks,
                    return_exceptions=True
                )

                rows = [
                    item for item in results
                    if isinstance(item, dict)
                ]

                if len(rows) < MIN_EXCHANGES:
                    continue

                for direction in ("LONG", "SHORT"):
                    if is_cooldown(base, direction):
                        continue

                    signal = score_direction(
                        rows,
                        direction
                    )

                    accepted, reason = validate_signal(
                        signal
                    )

                    if not accepted:
                        continue

                    message = build_message(
                        base,
                        signal
                    )

                    success = await send_telegram(
                        session,
                        message
                    )

                    if success:
                        save_alert(base, direction)
                        alerts_sent += 1

                        log.info(
                            "Alert sent: %s %s",
                            base,
                            direction
                        )

                    if alerts_sent >= MAX_ALERTS:
                        break

            log.info(
                "Scan finished. Alerts: %d",
                alerts_sent
            )

        finally:
            if exchanges:
                await asyncio.gather(
                    *[
                        exchange.close()
                        for exchange in exchanges.values()
                    ],
                    return_exceptions=True
                )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Scanner stopped")
    except Exception:
        log.exception("Fatal scanner error")
        raise
