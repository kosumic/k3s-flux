import json
import logging
import os
import smtplib
import sqlite3
import ssl
import time
from datetime import UTC, datetime
from decimal import Decimal
from email.message import EmailMessage
from pathlib import Path
from threading import Thread
from urllib.request import urlopen


DATABASE = "/data/btc.sqlite"
READY = Path("/tmp/last-poll")
TRADES = "https://api.kraken.com/0/public/Trades?pair=XBTUSD"
STEP = 500
DEBOUNCE_SECONDS = 30


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS checkpoint (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            cursor TEXT, trade_id INTEGER, price TEXT
        );
        CREATE TABLE IF NOT EXISTS outbox (
            id INTEGER PRIMARY KEY, trade_id INTEGER, level INTEGER,
            direction TEXT, price TEXT, traded_at REAL
        );
        CREATE TABLE IF NOT EXISTS pending_crossings (
            level INTEGER NOT NULL UNIQUE, direction TEXT NOT NULL,
            trade_id INTEGER NOT NULL, price TEXT NOT NULL, traded_at REAL NOT NULL
        );
    """)


def record(db, checkpoint, trades, cursor):
    if not trades:
        return
    if checkpoint is None:
        trades = trades[-1:]
        last_id, previous = 0, None
    else:
        _, last_id, previous = checkpoint

    with db:
        for price, _, traded_at, _, _, _, trade_id in trades:
            if trade_id <= last_id:
                continue
            # The last trade price held until this trade, even if this one reverses it.
            cutoff = traded_at - DEBOUNCE_SECONDS
            db.execute("""
                INSERT INTO outbox (trade_id, level, direction, price, traded_at)
                SELECT trade_id, level, direction, price, traded_at FROM pending_crossings
                WHERE traded_at <= ? ORDER BY traded_at, rowid
            """, (cutoff,))
            db.execute("DELETE FROM pending_crossings WHERE traded_at <= ?", (cutoff,))
            band = int(Decimal(price) // STEP)
            if previous is not None:
                old_band = int(Decimal(previous) // STEP)
                if band > old_band:
                    levels = range(old_band + 1, band + 1)
                    direction = "up"
                else:
                    levels = range(old_band, band, -1)
                    direction = "down"
                for index in levels:
                    level = index * STEP
                    # Recrossing an unconfirmed level restores its original side.
                    cancelled = db.execute("DELETE FROM pending_crossings WHERE level = ?",
                                           (level,)).rowcount
                    if not cancelled:
                        db.execute("""
                            INSERT INTO pending_crossings (level, direction, trade_id, price, traded_at)
                            VALUES (?, ?, ?, ?, ?)
                        """, (level, direction, trade_id, price, traded_at))
            previous, last_id = price, trade_id

        db.execute("INSERT OR REPLACE INTO checkpoint VALUES (1, ?, ?, ?)",
                   (cursor, last_id, previous))


def smtp_connection():
    host = os.environ["SMTP_HOST"]
    port = int(os.environ["SMTP_PORT"])
    context = ssl.create_default_context()
    if os.environ.get("SMTP_SECURE", "true").lower() == "true":
        smtp = smtplib.SMTP_SSL(host, port, context=context, timeout=20)
    else:
        smtp = smtplib.SMTP(host, port, timeout=20)
        smtp.starttls(context=context)
    try:
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
    except Exception:
        smtp.close()
        raise
    return smtp


def deliver(row):
    _, trade_id, level, direction, price, traded_at = row
    message = EmailMessage()
    message["From"] = os.environ["SMTP_FROM"]
    message["To"] = os.environ["ALERT_TO"]
    message["Subject"] = f"BTC crossed {direction} through ${level:,}"
    key = f"kraken-btc-usd-{trade_id}-{level}"
    message["Message-ID"] = f"<{key}@btc-monitor.local>"
    message["Resend-Idempotency-Key"] = key
    timestamp = datetime.fromtimestamp(traded_at, UTC).isoformat()
    message.set_content(f"Kraken BTC/USD crossed {direction} through ${level:,}.\n"
                        f"Trade price: ${Decimal(price):,.2f}\nTime: {timestamp}")
    with smtp_connection() as smtp:
        smtp.send_message(message)


def send_pending():
    db = sqlite3.connect(DATABASE, timeout=30)
    delay = 2
    while True:
        try:
            row = db.execute("SELECT * FROM outbox ORDER BY id LIMIT 1").fetchone()
            if row is None:
                time.sleep(1)
                continue
            deliver(row)
            with db:
                db.execute("DELETE FROM outbox WHERE id = ?", (row[0],))
            logging.info("SMTP accepted trade %s level %s", row[1], row[2])
            delay = 2
        except Exception as error:
            logging.warning("Delivery retry in %ss (%s)", delay, type(error).__name__)
            time.sleep(delay)
            delay = min(300, delay * 2)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    db = sqlite3.connect(DATABASE, timeout=30)
    initialize(db)
    Thread(target=send_pending, daemon=True).start()
    delay = 2
    while True:
        try:
            checkpoint = db.execute("SELECT cursor, trade_id, price FROM checkpoint").fetchone()
            query = "&count=1" if checkpoint is None else f"&since={checkpoint[0]}"
            with urlopen(TRADES + query, timeout=15) as response:
                data = json.load(response)
            if data["error"]:
                raise ValueError(data["error"])
            result = data["result"]
            trades = result["XXBTZUSD"]
            record(db, checkpoint, trades, result["last"])
            if trades and checkpoint is None:
                logging.info("Seeded BTC/USD at %s (trade %s)", trades[-1][0], trades[-1][-1])
            if trades or checkpoint:
                READY.touch()
            delay = 2
        except Exception as error:
            logging.warning("Feed retry (%s)", error)
            delay = min(60, delay * 2)
        time.sleep(delay)


if __name__ == "__main__":
    main()
