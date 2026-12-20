
#!/usr/bin/env python3
# RADAR MULTI X SUPREME
# Multi-exchange crypto monitoring - NO TRADE EXECUTION

import os
import time
import math
import asyncio
import logging
import sqlite3
import statistics
import html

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
MIN_VOLUME_USD = float(os.getenv("MIN_VOLUME_USD", "30000000"))

MIN_SCORE = float(os.getenv("MIN_SCORE", "85"))
MIN_COVERAGE = float(os.getenv("MIN_COVERAGE", "0.70"))
MIN_EXCHANGES = int(os.getenv("MIN_EXCHANGES_CONFIRM", "2"))

COOLDOWN_SEC = int(os.getenv("COOLDOWN_SEC", "1800"))
MAX_ALERTS = int(os.getenv("MAX_ALERTS_PER_CYCLE", "5"))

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

# ================ MACD / VOLUME / VOLATILITY ================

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
        price = float(trade.get("price") or 0)
        amount = float(trade.get("amount") or 0)

        value = price * amount

        if value > 0:
            notionals.append(value)

    median_value = (
        statistics.median(notionals)
        if notionals else 0
    )

    large_threshold = max(
        50000.0,
        median_value * 10
    )

    for trade in trades:
        price = float(trade.get("price") or 0)
        amount = float(trade.get("amount") or 0)

        value = price * amount
        side = (trade.get("side") or "").lower()

        if side == "buy":
            buy_volume += value

            if value >= large_threshold:
                large_buy += value

        elif side == "sell":
            sell_volume += value

            if value >= large_threshold:
                large_sell += value

    cvd = buy_volume - sell_volume

    large_delta = large_buy - large_sell

    return cvd, large_delta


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


def valid_market(market):
    return (
        market.get("active", True)
        and market.get("swap")
        and market.get("linear")
        and market.get("quote") in ("USDT", "USDC")
        and market.get("settle") in ("USDT", "USDC")
    )

# ================ MARKET UNIVERSE ================

def get_quote_volume(ticker):
    value = ticker.get("quoteVolume")

    if value is not None:
        try:
            value = float(value)
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass

    base_volume = ticker.get("baseVolume")
    last_price = ticker.get("last")

    try:
        if base_volume is not None and last_price is not None:
            value = float(base_volume) * float(last_price)
            return value if value > 0 else 0.0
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

                if not base:
                    continue

                ticker = tickers.get(symbol)

                if not ticker:
                    continue

                quote_volume = get_quote_volume(ticker)

                if quote_volume < MIN_VOLUME_USD:
                    continue

                key = base.upper()

                if key not in volumes:
                    volumes[key] = {}

                volumes[key][name] = max(
                    volumes[key].get(name, 0),
                    quote_volume
                )

        except Exception as exc:
            log.warning(
                "Universe error %s: %s",
                name,
                exc
            )

    ranked = []

    for base, venue_volumes in volumes.items():
        total_volume = sum(venue_volumes.values())

        ranked.append((base, total_volume))

    ranked.sort(key=lambda item: item[1], reverse=True)

    selected = [
        base for base, _ in ranked[:MAX_SYMBOLS]
    ]

    log.info(
        "Universe: %d symbols selected",
        len(selected)
    )

    return selected


def find_symbol(exchange, base):
    candidates = []

    for symbol, market in exchange.markets.items():
        if not valid_market(market):
            continue

        if market.get("base", "").upper() != base.upper():
            continue

        candidates.append(symbol)

    if not candidates:
        return None

    # Prefer USDT settled perpetual markets.
    candidates.sort(
        key=lambda symbol: (
            exchange.markets[symbol].get("quote") == "USDT",
            exchange.markets[symbol].get("settle") == "USDT"
        ),
        reverse=True
    )

    return candidates[0]


# ================ ORDER BOOK METRICS ================

def calculate_orderbook_metrics(orderbook):
    bids = orderbook.get("bids") or []
    asks = orderbook.get("asks") or []

    if not bids or not asks:
        return None, None

    try:
        bid_price = float(bids[0][0])
        ask_price = float(asks[0][0])

        if bid_price <= 0 or ask_price <= 0:
            return None, None

        midpoint = (bid_price + ask_price) / 2

        spread_pct = (
            (ask_price - bid_price) / midpoint
        ) * 100

        bid_value = sum(
            float(price) * float(amount)
            for price, amount in bids[:20]
        )

        ask_value = sum(
            float(price) * float(amount)
            for price, amount in asks[:20]
        )

        total = bid_value + ask_value

        if total <= 0:
            return None, spread_pct

        imbalance = (
            (bid_value - ask_value) / total
        )

        return imbalance, spread_pct

    except (TypeError, ValueError, IndexError):
        return None, None


# ================ TIMEFRAME HELPERS ================

def timeframe_to_ms(timeframe):
    units = {
        "m": 60_000,
        "h": 3_600_000,
        "d": 86_400_000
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
        "base": base,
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
        log.debug("%s ticker %s: %s", name, base, exc)

    try:
        candles = await exchange.fetch_ohlcv(
            symbol,
            timeframe=TIMEFRAME,
            limit=150
        )

        now_ms = exchange.milliseconds()
        duration_ms = timeframe_to_ms(TIMEFRAME)

        # Exclude the currently forming candle.
        candles = [
            candle for candle in candles
            if int(candle[0]) + duration_ms <= now_ms
        ]

        if len(candles) >= 100:
            closes = [
                float(candle[4])
                for candle in candles
            ]

            volumes = [
                float(candle[5])
                for candle in candles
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
        log.debug("%s OHLCV %s: %s", name, base, exc)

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
        log.debug("%s trades %s: %s", name, base, exc)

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
        log.debug("%s orderbook %s: %s", name, base, exc)

    # Count only indicators that actually returned valid values.
    feature_fields = (
        "ema7",
        "ema25",
        "ema99",
        "rsi",
        "macd",
        "volume_ratio",
        "atr_pct",
        "bb_width",
        "cvd",
        "large_delta",
        "book_imbalance",
        "spread_pct"
    )

    result["features"] = sum(
        result[field] is not None
        for field in feature_fields
    )

    return result

# ================ SIGNAL SCORING ================

def score_direction(rows, direction):
    if direction not in ("LONG", "SHORT"):
        return None

    valid_rows = [
        row for row in rows
        if row.get("price") is not None
        and row.get("features", 0) >= 7
    ]

    if not valid_rows:
        return None

    scores = []
    supports = 0
    feature_checks = 0
    feature_available = 0

    for row in valid_rows:
        score = 0.0
        checks = 0
        available = 0

        def add_feature(value, weight, condition):
            nonlocal score, checks, available

            checks += 1

            if value is None:
                return

            available += 1

            if condition(value):
                score += weight

        is_long = direction == "LONG"

        # Trend structure
        ema7 = row.get("ema7")
        ema25 = row.get("ema25")
        ema99 = row.get("ema99")

        if all(v is not None for v in (ema7, ema25, ema99)):
            checks += 1
            available += 1

            trend_ok = (
                ema7 > ema25 > ema99
                if is_long
                else ema7 < ema25 < ema99
            )

            if trend_ok:
                score += 20

        # RSI momentum
        rsi = row.get("rsi")

        add_feature(
            rsi,
            10,
            lambda v: 50 <= v <= 68
            if is_long
            else 32 <= v <= 50
        )

        # MACD direction
        macd = row.get("macd")

        add_feature(
            macd,
            10,
            lambda v: v > 0 if is_long else v < 0
        )

        # Volume expansion
        volume_ratio = row.get("volume_ratio")

        add_feature(
            volume_ratio,
            15,
            lambda v: v >= 1.5
        )

        # CVD: executed aggressive trade-flow proxy.
        cvd = row.get("cvd")

        add_feature(
            cvd,
            15,
            lambda v: v > 0 if is_long else v < 0
        )

        # Large executed trades proxy, not wallet identity.
        large_delta = row.get("large_delta")

        add_feature(
            large_delta,
            10,
            lambda v: v > 0 if is_long else v < 0
        )

        # Order book imbalance
        imbalance = row.get("book_imbalance")

        add_feature(
            imbalance,
            15,
            lambda v: v >= 0.15
            if is_long
            else v <= -0.15
        )

        # Spread quality
        spread = row.get("spread_pct")

        add_feature(
            spread,
            5,
            lambda v: 0 <= v <= 0.25
        )

        if checks:
            normalized = (
                score / sum((
                    20, 10, 10, 15,
                    15, 10, 15, 5
                ))
            ) * 100

            scores.append(normalized)

        feature_checks += checks
        feature_available += available

        # Venue directional confirmation:
        # at least CVD or order-book support.
        cvd_support = (
            cvd is not None
            and (cvd > 0 if is_long else cvd < 0)
        )

        book_support = (
            imbalance is not None
            and (
                imbalance >= 0.15
                if is_long
                else imbalance <= -0.15
            )
        )

        if cvd_support or book_support:
            supports += 1

    if not scores:
        return None

    average_score = statistics.mean(scores)

    coverage = (
        feature_available / feature_checks
        if feature_checks else 0
    )

    return {
        "direction": direction,
        "score": round(average_score, 1),
        "coverage": round(coverage, 2),
        "venues": len(valid_rows),
        "confirmations": supports,
        "rows": valid_rows
    }


# ================ CROSS-EXCHANGE VALIDATION ================

def price_dispersion_pct(rows):
    prices = [
        float(row["price"])
        for row in rows
        if row.get("price") and row["price"] > 0
    ]

    if len(prices) < 2:
        return None

    midpoint = statistics.mean(prices)

    if midpoint <= 0:
        return None

    return (
        (max(prices) - min(prices)) / midpoint
    ) * 100


def validate_signal(signal):
    if not signal:
        return False, "لا توجد بيانات كافية"

    if signal["score"] < MIN_SCORE:
        return False, "الدرجة أقل من الحد المطلوب"

    if signal["coverage"] < MIN_COVERAGE:
        return False, "تغطية المؤشرات غير كافية"

    if signal["venues"] < MIN_EXCHANGES:
        return False, "عدد المنصات غير كافٍ"

    if signal["confirmations"] < MIN_EXCHANGES:
        return False, "تأكيد التدفق أو دفتر الأوامر غير كافٍ"

    dispersion = price_dispersion_pct(signal["rows"])

    if dispersion is None:
        return False, "لا يمكن مقارنة الأسعار بين منصتين"

    if dispersion > 1.0:
        return False, "تباعد الأسعار تجاوز 1%"

    return True, "مستوفية للشروط"


# ================ ARABIC ALERT MESSAGE ================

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

    supporting = []

    for row in rows:
        cvd = row.get("cvd")
        book = row.get("book_imbalance")

        if (
            cvd is not None
            and (cvd > 0 if direction == "LONG" else cvd < 0)
        ):
            supporting.append(
                f'{row["exchange"]}: تدفق صفقات مؤيد'
            )

        elif (
            book is not None
            and (
                book >= 0.15
                if direction == "LONG"
                else book <= -0.15
            )
        ):
            supporting.append(
                f'{row["exchange"]}: دفتر أوامر مؤيد'
            )

    support_text = "\n".join(supporting[:5]) or "لا يوجد"

    return (
        f"🚨 RADAR MULTI X SUPREME\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🪙 العملة: {base}/USDT\n"
        f"📊 الاتجاه: {direction_ar}\n"
        f"⭐ الدرجة: {signal['score']}/100\n"
        f"📈 تغطية المؤشرات: {signal['coverage'] * 100:.0f}%\n"
        f"💰 متوسط السعر المرصود: {average_price:.8g}\n"
        f"🔀 تباعد الأسعار: {dispersion:.3f}%\n"
        f"🏦 المنصات: {venues}\n"
        f"✅ التأكيدات: {signal['confirmations']}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"أسباب التأييد:\n{support_text}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ الدرجة ليست احتمال ربح أو ضمان صعود.\n"
        f"⚠️ large trades مؤشر لحجم التنفيذ وليست إثبات هوية الحيتان.\n"
        f"⚠️ مراقبة فقط؛ لا ينفذ صفقات."
    )


# ================ TELEGRAM ================

async def send_telegram(session, message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram secrets missing; preview only")
        print(message)
        return False

    url = (
        f"https://api.telegram.org/"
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

            log.error("Telegram rejected message: %s", data)
            return False

    except Exception as exc:
        log.error("Telegram send error: %s", exc)
        return False


# ================ MAIN SCAN ================

async def main():
    init_db()

    exchanges = {}

    timeout = aiohttp.ClientTimeout(total=25)

    async with aiohttp.ClientSession(
        timeout=timeout
    ) as session:

        try:
            exchanges = await connect_exchanges()

            if not exchanges:
                log.error("No exchange is available")
                return

            universe = await get_universe(exchanges)

            alerts_sent = 0

            for index, base in enumerate(universe, start=1):
                if alerts_sent >= MAX_ALERTS:
                    break

                log.info(
                    "Scanning %s/%s: %s",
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
                    result for result in results
                    if isinstance(result, dict)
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
                "Scan finished. Alerts sent: %d",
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
        log.info("Stopped by user")
    except Exception:
        log.exception("Fatal scanner error")
        raise
