"""ABD evreni (S&P 500 + Nasdaq-100 + Dow 30) icin GUNLUK, gecmise donuk Skor
gecmisi olusturan backfill script'i - bist/bist_backfill_daily.py'nin ABD
karsiligi (2026-12-08). Elle (ya da aylik cron ile) calistirilir, canli
taramanin parcasi DEGILDIR. AYNI ilke: EKLEMELI - sadece score_history'de
HENUZ OLMAYAN (ticker, gun) ciftleri yazilir, tekrar calistirmak satir
biriktirmez.

ABD satirlari ortak tablolara "US:" onekiyle yazilir (bkz.
us_market_data.US_KEY_PREFIX). RS kiyasi S&P 500 (^GSPC).

Kullanim (backend/us/ dizininden):
    python3 us_backfill_daily.py [GUN_SAYISI] [--dump-ohlc DOSYA.pkl]
--dump-ohlc: cekilen ham gunluk mumlari (ticker -> DataFrame) pickle olarak
kaydeder - ABD backtest'i ayni veriyi Yahoo'ya tekrar gitmeden kullanabilsin
diye (bkz. CLAUDE.md "ABD backtest'i").
"""

import os
import pickle
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

import yfinance as yf

import us_market_data as us  # bist/ dizinini sys.path'e o ekler
import bist_indicators as indicators  # noqa: E402
import bist_scanner as scanner  # noqa: E402

args = [a for a in sys.argv[1:]]
DUMP_PATH = None
if "--dump-ohlc" in args:
    i = args.index("--dump-ohlc")
    DUMP_PATH = args[i + 1]
    del args[i:i + 2]
BACKFILL_DAYS = int(args[0]) if args else 365
BACKFILL_START = (datetime.now() - timedelta(days=BACKFILL_DAYS)).strftime("%Y-%m-%d")
WARMUP_START = (datetime.now() - timedelta(days=BACKFILL_DAYS + 180)).strftime("%Y-%m-%d")
MAX_WORKERS = 4


def load_existing_dates() -> dict:
    conn = scanner.get_db_connection()
    try:
        cur = conn.execute(
            "SELECT ticker, substr(timestamp, 1, 10) AS d FROM score_history WHERE ticker LIKE ?",
            (us.US_KEY_PREFIX + "%",),
        )
        existing: dict = {}
        for ticker, d in cur.fetchall():
            existing.setdefault(ticker, set()).add(d)
        return existing
    finally:
        conn.close()


def compute_daily_rows(ticker: str, hist, benchmark_pct, existing_dates: set):
    """bist_backfill_daily.compute_daily_rows() ile AYNI skor hesabi."""
    closes = hist["Close"]
    ema9, ema21 = indicators.ema_series_pair(closes)
    rsi_vals = indicators.rsi_series(closes)
    _, _, macd_hist = indicators.macd_series(closes)
    bb_upper, _, bb_lower = indicators.bollinger_bands_series(closes)
    adx_vals = indicators.adx_series(hist)
    daily_pct = closes.pct_change() * 100
    key = us.US_KEY_PREFIX + ticker

    rows = []
    for ts in closes.index:
        date_str = ts.strftime("%Y-%m-%d")
        if date_str < BACKFILL_START or date_str in existing_dates:
            continue
        price = float(closes.loc[ts])
        e9, e21 = ema9.loc[ts], ema21.loc[ts]
        signal_1d = "AL" if e9 > e21 else "SAT" if e9 < e21 else "NOTR"
        hv = macd_hist.loc[ts]
        signal_macd = "AL" if hv > 0 else "SAT" if hv < 0 else "NOTR"
        rsi_val = float(rsi_vals.loc[ts]) if rsi_vals.loc[ts] == rsi_vals.loc[ts] else float("nan")
        upper, lower = bb_upper.loc[ts], bb_lower.loc[ts]
        bb_percent = (
            (price - lower) / (upper - lower) * 100.0
            if upper == upper and lower == lower and upper != lower else float("nan")
        )
        adx_val = float(adx_vals.loc[ts]) if adx_vals.loc[ts] == adx_vals.loc[ts] else float("nan")
        d_pct = daily_pct.loc[ts]
        bench = benchmark_pct.get(date_str, float("nan"))
        rel_strength = (d_pct - bench) if d_pct == d_pct and bench == bench else float("nan")
        rows.append({
            "date": date_str,
            "ticker": key,
            "score_raw": indicators.confluence_score_raw(signal_1d, signal_macd, rsi_val, bb_percent, rel_strength),
            "score": indicators.confluence_label(signal_1d, signal_macd, rsi_val, bb_percent, adx_val, rel_strength),
            "price": price,
        })
    return rows


def signal_transitions(rows):
    transitions = []
    prev = None
    for row in rows:
        if row["score"] != prev and row["score"] in scanner._STRONG_SIGNAL_LABELS:
            transitions.append(row)
        prev = row["score"]
    return transitions


def _fetch(ticker):
    # Yahoo rate-limit'e karsi: bos/hatali yanitta artan beklemeyle 3 deneme.
    for attempt in range(3):
        try:
            hist = yf.Ticker(ticker).history(start=WARMUP_START, interval="1d", auto_adjust=False)
            if hist is not None and not hist.empty:
                return hist
        except Exception:
            pass
        time.sleep(5 * (attempt + 1))
    return None


def main():
    tickers = us.US_TICKERS
    print(f"{len(tickers)} ABD hissesi. Mevcut US score_history tarihleri yukleniyor...")
    existing = load_existing_dates()
    bench_hist = yf.Ticker(us.US_BENCHMARK_TICKER).history(start=WARMUP_START, interval="1d", auto_adjust=False)
    # Tarih string'iyle anahtarlanir (hisse/endeks DataFrame index'lerinin
    # saat dilimi ayni olsa da string anahtar daha saglam).
    benchmark_pct = {
        ts.strftime("%Y-%m-%d"): v for ts, v in (bench_hist["Close"].pct_change() * 100).items()
    }

    ohlc = {}
    all_scores, all_signals = [], []
    done = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(_fetch, t): t for t in tickers}
        for future in as_completed(futures):
            t = futures[future]
            done += 1
            hist = future.result()
            if hist is None or hist.empty:
                print(f"[{done}/{len(tickers)}] {t}: veri yok")
                continue
            if DUMP_PATH:
                ohlc[t] = hist
            rows = compute_daily_rows(t, hist, benchmark_pct, existing.get(us.US_KEY_PREFIX + t, set()))
            all_scores.extend(rows)
            all_signals.extend(signal_transitions(rows))
            if done % 50 == 0 or done == len(tickers):
                print(f"[{done}/{len(tickers)}] tamamlandi")

    if DUMP_PATH:
        with open(DUMP_PATH, "wb") as f:
            pickle.dump({"ohlc": ohlc, "benchmark": bench_hist}, f)
        print(f"Ham mumlar kaydedildi: {DUMP_PATH} ({len(ohlc)} hisse)")

    all_scores.sort(key=lambda r: (r["date"], r["ticker"]))
    all_signals.sort(key=lambda r: (r["date"], r["ticker"]))
    with scanner._DB_LOCK:
        conn = scanner.get_db_connection()
        try:
            conn.executemany(
                """INSERT INTO score_history (timestamp, ticker, score_raw, score, price, source)
                   VALUES (:timestamp, :ticker, :score_raw, :score, :price, 'backfill')""",
                [{**r, "timestamp": f"{r['date']} 00:00:00"} for r in all_scores],
            )
            conn.executemany(
                """INSERT INTO signal_log
                       (timestamp, ticker, score, price, daily_pct, rsi, adx, rel_strength, source)
                   VALUES (:timestamp, :ticker, :score, :price, NULL, NULL, NULL, NULL, 'backfill')""",
                [{**r, "timestamp": f"{r['date']} 00:00:00"} for r in all_signals],
            )
            conn.commit()
        finally:
            conn.close()
    print(f"Tamamlandi: {len(all_scores)} yeni ABD skor satiri, {len(all_signals)} guclu sinyal gecisi (source='backfill').")


if __name__ == "__main__":
    main()
