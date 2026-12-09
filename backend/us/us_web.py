"""ABD taramasinin sunucu tarafi durumu ve arka plan dongusu (2026-12-08) -
bist_web.py'deki _state/_run_scan/_scan_loop/_ensure_scanned_once ucluesunun
ABD karsiligi. Flask route'lari BURADA DEGIL, bist_web.py'de (tek Flask
uygulamasi, ?market=US parametresiyle dallaniyor) - bu modul sadece ABD
verisini toplar ve bellek-ici state'te tutar.

Bagimlilik yonu: bist_web.py bu dosyayi import eder; bu dosya bist_web.py'yi
HIC import ETMEZ (dairesel olurdu). Yahoo yukunu sinirlamak icin tarama
bist_web.py'nin _scan_lock'unu PAYLASIR (start_us_scan_thread(scan_lock)) -
BIST ve ABD taramalari ayni anda calismaz, iki piyasanin ust uste bindigi
saatlerde (TR 16:30-18:30) sirayla calisir.
"""

import threading
import time
from datetime import datetime

import us_market_data as us  # bist/ dizinini sys.path'e o ekler
import bist_indicators as indicators  # noqa: E402
import bist_paper_trading as paper_trading  # noqa: E402
import bist_scanner as scanner  # noqa: E402
import bist_yahoo as yahoo  # noqa: E402
import notification  # noqa: E402

us_state_lock = threading.Lock()
us_state = {
    "rows": [],
    "missing_count": 0,
    "updated_at": None,
    "last_scan_duration_seconds": None,
    "last_scan_ticker_count": None,
}


def _sanitize(value):
    if isinstance(value, float) and value != value:
        return None
    return value


def _sort_key(row):
    daily = row["daily"]
    daily_sort = -daily if daily == daily else float("inf")
    return (indicators.SCORE_ORDER.get(row["score"], 3), daily_sort)


def _earnings_ok(row) -> bool:
    """Otomatik alim aday filtresi: bilancoya US_EARNINGS_BLACKOUT_DAYS gun
    (veya daha az) kala alim yapilmaz - bilanco gunu %10-20'lik bosluklar
    ABD'de siradan, stop'u anlamsiz kilabiliyor."""
    return not us.has_earnings_soon(row["ticker"])


def run_us_scan():
    """Tam ABD taramasi - cagiran taraf paylasilan tarama kilidini ZATEN
    almis olmali (bkz. modul aciklamasi). Skor gecmisi/sinyal kaydi ortak
    tablolara "US:" onekiyle yazilir; Telegram SKOR sinyali bildirimi ABD
    icin GONDERILMEZ (sadece signal_log). Ardindan USD sanal hesabin dongusu
    (cikis kurallari + auto_enabled ise otomatik alim) calisir."""
    # Yahoo rate-limit duraklatmasi (bkz. bist_yahoo.py) - BIST'in
    # _run_scan()'iyle ayni kurallar: duraklatmada tarama baslamaz; tarama
    # ortasinda 429 gelirse onceki tam tablo korunur.
    yahoo.ensure_allowed()
    started = time.time()
    open_tickers = [p["ticker"] for p in paper_trading.get_paper_positions("USD")]
    tickers = list(dict.fromkeys(us.US_TICKERS + open_tickers))
    rows_by_ticker, _missing = us.fetch_us_rows(tickers)
    if yahoo.paused():
        with us_state_lock:
            has_previous = bool(us_state["rows"])
        if has_previous or not rows_by_ticker:
            raise yahoo.YahooPaused("ABD taramasi sirasinda Yahoo rate-limit - onceki tablo korunuyor")
    rows = sorted(rows_by_ticker.values(), key=_sort_key)

    flags = scanner.get_all_ticker_flags()
    for row in rows:
        row.update(us.index_flags(row["ticker"]))
        row["ticker_flag"], row["ticker_note"] = flags.get(us.US_KEY_PREFIX + row["ticker"], (None, None))

    if rows:
        scanner.log_signal_changes(rows, key_prefix=us.US_KEY_PREFIX, notify=False)
        scanner.log_score_history(rows, key_prefix=us.US_KEY_PREFIX)
        try:
            paper_trading.run_paper_trading_cycle(
                rows, market="USD", key_prefix=us.US_KEY_PREFIX,
                min_vol20=us.US_MIN_VOL20, candidate_filter=_earnings_ok,
            )
        except Exception as e:
            print("ABD sanal al-sat (USD) hatasi:", e)

    with us_state_lock:
        us_state["rows"] = [{k: _sanitize(v) for k, v in r.items()} for r in rows]
        us_state["missing_count"] = max(0, len(tickers) - len(rows_by_ticker))
        us_state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        us_state["last_scan_duration_seconds"] = time.time() - started
        us_state["last_scan_ticker_count"] = len(tickers)


_FAILURE_ALERT_THRESHOLD = 3


def _us_scan_loop(scan_lock):
    failures = 0
    alert_sent = False
    while True:
        try:
            if us.is_us_market_open():
                with scan_lock:
                    run_us_scan()
            failures = 0
            alert_sent = False
        except yahoo.YahooPaused as e:
            print("ABD taramasi atlandi:", e)
        except Exception as e:
            print("ABD tarama hatasi:", e)
            failures += 1
            if failures >= _FAILURE_ALERT_THRESHOLD and not alert_sent:
                notification.send_health_alert(
                    f"ABD tarama döngüsü {failures} kez üst üste başarısız oldu.\nSon hata: {e}"
                )
                alert_sent = True
        time.sleep(us.US_REFRESH_SECONDS)


def ensure_us_scanned_once(scan_lock):
    """bist_web._ensure_scanned_once()'in ABD karsiligi - ABD sekmesi ilk kez
    acildiginda (hic tarama yapilmamissa) piyasa saatinden bagimsiz BIR KEZ
    tarar (kapaliyken son kapanis verisi). Ilk istek ~1-2 dakika surebilir."""
    with us_state_lock:
        if us_state["updated_at"] is not None:
            return
    with scan_lock:
        with us_state_lock:
            if us_state["updated_at"] is not None:
                return
        run_us_scan()


def start_us_scan_thread(scan_lock):
    threading.Thread(target=_us_scan_loop, args=(scan_lock,), daemon=True).start()
