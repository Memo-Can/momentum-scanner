#!/usr/bin/env python3
"""bist_scanner.py'nin canli verisini yerel bir web arayuzunde gosterir.

Mevcut bist_scanner modulunun tum tarama/indikator mantigini (fetch_row,
fetch_with_retry, confluence_label vb.) OLDUGU GIBI yeniden kullanir - burada
sadece bu veriyi bir arka plan thread'inde BIST_REFRESH_SECONDS'ta bir tazeleyip
basit bir JSON API + HTML sayfasi uzerinden sunuyoruz. Tarama mantigi
degismedi, sadece terminal yerine tarayicida gosteriliyor.

Bu dosya (ve bist_scanner.py/bist_terminal.py/bist_paper_trading.py/
bist_market_data.py/bist_indicators.py/bist_backfill_daily.py) 2026-11-14'te
backend/bist/ klasorune tasindi (bkz. CLAUDE.md "Dosyalar bist/ klasorune
tasindi") - settings.py/admin.py/notification.py BILEREK backend/'de KALDI
(bu dosyalar bist-ozel degil, baska piyasalar eklenirse de kullanilabilir
olacak sekilde tasarlandi), bu yuzden bu dosya onlari bulabilmek icin
backend/'i sys.path'e ekliyor (asagida).

Lokal gelistirme icin calistirmak:
    python3 backend/bist/bist_web.py
Sonra tarayicida: http://127.0.0.1:5000

Production'da (VPS) artik gunicorn kullaniliyor (bkz. CLAUDE.md "Deploy
sureci" - TEK worker VE yuksek timeout ZORUNLU, nedeni orada aciklaniyor),
WorkingDirectory backend/bist/ olmali:
    gunicorn -w 1 --worker-class gthread --threads 4 --timeout 180 -b 127.0.0.1:5000 bist_web:app

Sayfa acikken tablo BIST_REFRESH_SECONDS'a yakin bir surede kendiliginden
yenilenir (JS polling ile /api/rows'a istek atar). Bir hisseye tiklayinca
sag panelde 3 aylik mum grafigi + istege bagli indikator katmanlari
(EMA/Bollinger/MACD/RSI) + Skor Gecmisi (gunluk/saatlik/5 dakikalik) gosterilir.
"""

import functools
import os
import sys
import threading
import time
from datetime import datetime, timedelta

# backend/bist/'teki dosyalar backend/'de KALAN modulleri (admin/notification/
# settings) bulabilsin diye ust dizin sys.path'e eklenir - bkz. yukaridaki
# modul docstring'i.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import admin  # noqa: E402
import bist_indicators as indicators  # noqa: E402
import bist_market_data as market_data  # noqa: E402
import notification  # noqa: E402
import bist_paper_trading as paper_trading  # noqa: E402
import bist_scanner as scanner  # noqa: E402
import bist_yahoo as yahoo  # noqa: E402
import ia  # noqa: E402
import settings  # noqa: E402
import yfinance as yf  # noqa: E402

# ABD sekmesi (2026-12-08) - backend/us/ (us_market_data/us_web) sys.path'e
# eklenir; bagimlilik TEK yonlu (us_* modulleri bist_web'i import ETMEZ).
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "us"))
import us_market_data as us_market  # noqa: E402
import us_web  # noqa: E402
from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash

# frontend/ hala proje kokunde (backend/'in kardesi) - bu dosya artik
# backend/bist/ icinde oldugu icin yol İKİ ust dizine cikiyor (eskiden
# backend/'den TEK ust dizine cikmak yetiyordu).
_FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "..", "frontend")
app = Flask(
    __name__,
    template_folder=os.path.join(_FRONTEND_DIR, "templates"),
    static_folder=os.path.join(_FRONTEND_DIR, "static"),
)
# nginx reverse proxy X-Real-IP/X-Forwarded-For/X-Forwarded-Proto gonderiyor
# (bkz. /etc/nginx/sites-available) - bu olmadan request.remote_addr HER ZAMAN
# nginx'in kendi IP'sini (127.0.0.1) gorur, asagidaki login rate-limit'i de
# gercek istemciyi degil tek bir "sahte" IP'yi sinirlardi.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
# Sadece tooltip'ler + Sanal Al-Sat bolumu icin tek-kullanicili basit giris -
# coklu kullanici/kayit sistemi YOK. Sir (hash) asla koda/repoya yazilmaz,
# Telegram bot token/Firebase kimlik dosyasiyla AYNI desen: ortam degiskeni.
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=365)
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD_HASH = os.environ.get("ADMIN_PASSWORD_HASH")
# VPS'teki systemd servisi ADMIN_PASSWORD_HASH'i HER ZAMAN env degiskeniyle
# verir (bkz. CLAUDE.md "Kullanici girisi") - lokalde bu degisken tanimli
# DEGILSE bu bir lokal gelistirme ortami sayilir ve kullanici adi/sifre hic
# sorulmadan otomatik giris yapilmis kabul edilir. Boylece lokalde her hisse
# detayini/Sanal Al-Sat'i test etmek icin sir yonetmeye gerek kalmaz.
_LOCAL_AUTO_LOGIN = not ADMIN_PASSWORD_HASH

# FLASK_SECRET_KEY tanimliysa HER ZAMAN o kullanilir. Tanimli DEGILSE, SADECE
# _LOCAL_AUTO_LOGIN (yani ADMIN_PASSWORD_HASH da tanimsiz - lokal gelistirme)
# durumunda sabit bir lokal-dev anahtarina dusulur. ADMIN_PASSWORD_HASH
# tanimliyken (= "production" sayilan her ortam, VPS'teki systemd dahil)
# FLASK_SECRET_KEY eksikse uygulama ANINDA (import sirasinda) patlar - bu
# BILINCLI bir fail-fast: eskiden boyle bir durumda sessizce bu sabit (git'te
# herkese acik) anahtara dusuluyordu, bu da session cookie'lerinin sahte
# imzalanip login'in tamamen atlanabilmesi anlamina gelirdi (2026-11-02'de
# guvenlik taramasinda bulundu, bkz. CLAUDE.md). O sessiz dusus artik YASAK.
_FLASK_SECRET_KEY_ENV = os.environ.get("FLASK_SECRET_KEY")
if _FLASK_SECRET_KEY_ENV:
    app.secret_key = _FLASK_SECRET_KEY_ENV
elif _LOCAL_AUTO_LOGIN:
    app.secret_key = "local-dev-only-insecure-secret-key"
else:
    raise RuntimeError(
        "FLASK_SECRET_KEY ortam degiskeni tanimli degil. ADMIN_PASSWORD_HASH "
        "tanimli oldugu icin bu ortam production sayiliyor ve sabit/bilinen "
        "bir anahtara sessizce dusulmesine izin verilmiyor - once FLASK_SECRET_KEY'i "
        "export edin."
    )

# Sanal Al-Sat gibi para-benzeri verilere iliskin session cookie'si, production'da
# (ADMIN_PASSWORD_HASH tanimliyken) SADECE HTTPS uzerinden gonderilsin diye
# Secure isaretleniyor - lokal gelistirmede (http://127.0.0.1) bu True olsaydi
# tarayici cookie'yi hic göndermez, login hemen kirilirdi, bu yuzden SADECE
# production'da acik.
app.config["SESSION_COOKIE_SECURE"] = not _LOCAL_AUTO_LOGIN


def _is_logged_in():
    return _LOCAL_AUTO_LOGIN or bool(session.get("logged_in"))


def _login_required(view):
    """API endpoint'lerini login'e baglar - HTML tarafinda bir bolum
    gizlenmis olsa da, o bolumun API'sine DOGRUDAN istek atilarak veri
    cekilemesin diye gercek bir koruma (sadece gorsel gizleme degil)."""

    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not _is_logged_in():
            return jsonify({"error": "login required"}), 401
        return view(*args, **kwargs)

    return wrapped

_state_lock = threading.Lock()
_state = {
    "rows": [],
    "missing_count": 0,
    "updated_at": None,
    "last_scan_duration_seconds": None,
    "last_scan_ticker_count": None,
}

# Admin paneli (bkz. /api/admin/status) icin servis calisma suresi - modul
# import edildigi (= process (re)basladigi) anda sabitlenir. gunicorn TEK
# worker (-w 1) ile calistigi icin bu, process uptime'iyla BIREBIR aynidir.
_PROCESS_START_TIME = time.time()

# Gercek taramayi (Yahoo'ya giden tum istekler) hem _scan_loop() hem
# _ensure_scanned_once() cagirabilir - bu ikisinin AYNI ANDA, PARALEL
# calismasini onlemek icin TEK bir kilit (2026-11-03'te eklendi, bkz.
# _run_scan()/_scan_once()/_ensure_scanned_once()). Eskiden bu ikisi
# birbirinden habersizdi: piyasa acikken bir restart olduğunda
# _scan_loop()'un ilk dongusu ile (sayfayi hemen acan birinin tetikledigi)
# _ensure_scanned_once() AYNI ANDA calisip Yahoo'ya iki KAT (her biri
# ~700-800 istek) yuk bindirebiliyordu - gercek bir risk, cunku VPS'e her
# deploy/restart tam olarak bu senaryoyu olusturuyor.
_scan_lock = threading.Lock()

# BIST sekmelerinin sagindaki doviz/emtia/BIST100/BTC seridi - hisse
# taramasindan bagimsiz, kendi thread'inde ayni BIST_REFRESH_SECONDS ritmiyle
# calisir (ikisi de ayni yavaslikta ama farkli veri kumeleri cekiyor,
# birbirini bloklamasin diye ayri thread/lock).
_market_lock = threading.Lock()
_market_state = {"indicators": [], "updated_at": None}



def _sanitize(value):
    """NaN, JSON'da gecerli bir deger degildir (JS'te JSON.parse patlar) -
    bu yuzden tum float NaN degerleri None'a (JSON'da null) cevrilir."""
    if isinstance(value, float) and value != value:
        return None
    return value


def _row_to_json(row: dict) -> dict:
    return {k: _sanitize(v) for k, v in row.items()}


# Skor/MACD/Hacim/GunPoz/RSI/BB%/RS - "sinyal" bilgisi sayilan alanlar,
# 2026-11-04'te kullanici istegiyle SADECE login olana gonderiliyor (login
# olmayan kullanici sinyaller hakkinda bilgi alamamali). Gercek sunucu-tarafli
# gizleme - /api/rows'a/api/indicators'a DOGRUDAN istek atan biri de bu
# alanlari goremez, sadece frontend'de sutunlari gizlemek YETERSIZ olurdu
# (_login_required'daki ayni gerekce - bkz. yukarida). _state["rows"]/
# _chart_cache HER ZAMAN TAM veriyi tutar (login olanlar icin) - filtreleme
# SADECE yanit anında, bu iki fonksiyonla, bir KOPYA uzerinde yapilir.
# score_since (2026-11-05'te eklendi, bkz. CLAUDE.md "Skor'un yanina sinyal
# zamani sutunu") da buraya eklendi - Skor'un KENDISI gibi dogrudan sinyal
# bilgisi sayilir (hangi skorun NE ZAMANDAN BERI aktif oldugunu gosterir),
# ayni politika. day_stop/day_target/swing_stop/swing_target (2026-11-06'da
# BIST tablosuna GERI eklendi, bkz. CLAUDE.md) de buraya eklendi - stop/hedef
# seviyeleri Skor'un yonunu (AL/SAT) dolayli olarak aciga cikardigi icin
# (stop fiyatin ALTINDAYSA AL, USTUNDEYSE SAT yonu demektir) bu da dogrudan
# sinyal bilgisi sayilir - bu sutunlar zaten eskiden (2026-11-02'de
# kaldirilmadan once) de login-only idi. ticker_flag/ticker_note (2026-11-09'da
# eklendi, bkz. CLAUDE.md "Hisse isaretleri") - kullanicinin kendi arastirma
# notu, SADECE login olana gorunmesi gerektigini acikca belirtti.
_SIGNAL_ONLY_ROW_FIELDS = (
    "score", "score_since", "signal_macd", "volume_ratio", "day_range_pos",
    "rsi", "bb_percent", "rel_strength",
    "day_stop", "day_target", "swing_stop", "swing_target",
    "ticker_flag", "ticker_note",
)
_SIGNAL_ONLY_INDICATOR_FIELDS = ("rsi", "macd", "macd_signal", "macd_hist")


def _strip_signal_fields_from_row(row: dict) -> dict:
    if _is_logged_in():
        return row
    return {k: (None if k in _SIGNAL_ONLY_ROW_FIELDS else v) for k, v in row.items()}


def _strip_signal_fields_from_indicators(data: dict) -> dict:
    if _is_logged_in() or not data:
        return data
    return {k: v for k, v in data.items() if k not in _SIGNAL_ONLY_INDICATOR_FIELDS}


# Grafik/indikator/skor-gecmisi endpoint'leri icin onbellek - bist_scanner.py'deki
# _benchmark_cache ile AYNI desen (TTL = BIST_REFRESH_SECONDS-5). Bir hisse zaten
# secilip verisi cekildiyse, ayni hisseye kisa surede tekrar tiklandiginda
# (ya da farkli bir tarayicidan ayni hisseye bakildiginda) Yahoo'ya tekrar
# istek atmak yerine onbellekten donulur - tarama zaten 5 dakikada bir
# yenilendigi icin daha sik bir veriye ihtiyac yok.
_chart_cache = {}  # (endpoint_adi, ticker) -> (fetched_at, json'lanabilir deger)
CHART_CACHE_TTL = scanner.BIST_REFRESH_SECONDS - 5


def _cache_get(cache_key):
    cached = _chart_cache.get(cache_key)
    if cached and time.time() - cached[0] < CHART_CACHE_TTL:
        return cached[1]
    return None


def _cache_set(cache_key, value):
    _chart_cache[cache_key] = (time.time(), value)
    return value


def _resolve_scan_market() -> str:
    """Hisse tablosu/grafik uclarinin piyasasi (2026-12-08, ABD sekmesi):
    ?market=US ise ABD, aksi halde (eksik/gecersiz) BIST."""
    return "US" if (request.args.get("market") or "").upper() == "US" else "BIST"


def _scan_state(market: str):
    """(state_dict, lock) - BIST ya da ABD tarama state'i."""
    return (us_web.us_state, us_web.us_state_lock) if market == "US" else (_state, _state_lock)


def _db_key(ticker: str, market: str) -> str:
    """Ortak skor/isaret tablolarindaki anahtar - ABD icin "US:" onekli."""
    return (us_market.US_KEY_PREFIX + ticker) if market == "US" else ticker


def _skeleton_row(ticker: str, price, daily_pct) -> dict:
    """Birlesik havuzun (BIST100+ilk 300 kazandiran) DISINDA kalan, sadece
    fetch_all_bist_quotes()'un ucuz toplu taramasindan gorulen hisseler icin
    "iskelet" bir satir - fetch_row()'un pahali indikator hesaplamasi
    calismadigi icin skor/indikator alanlari YOK, SADECE fiyat/gunluk%
    doldurulur. `score="BEKLIYOR"` (confluence_label()'in asla uretmedigi,
    frontend'de SCORE_SYMBOLS'ta eslesmesi olmayan bir deger) secildi -
    None/null KULLANILMADI cunku frontend'deki `SCORE_SYMBOLS[r.score] ||
    r.score` deseni null icin literal "null" metni basardi; sayisal NaN
    alanlar ise zaten _row_to_json()'daki _sanitize() ile null'a cevrilip
    mevcut fmtPct/fmtRsi/vb. yardimcilarinca '-' olarak gosteriliyor (ayrica
    bir frontend degisikligi GEREKMEDI). SCORE_ORDER.get(..., 3) ile NOTR
    gibi sira ortasinda bir yere duser. 2026-11-03'te kullanici istegiyle
    eklendi - bkz. CLAUDE.md: "tum hisseler gorunsun, skoru eksik olanlarda
    islem yapilmasin."""
    nan = float("nan")
    return {
        "ticker": ticker,
        "sector": "-",
        "price": price if price is not None else nan,
        "daily": daily_pct if daily_pct is not None else nan,
        "d5": nan, "m1": nan, "y1": nan,
        "signal_1d": "NOTR", "signal_macd": "NOTR",
        "score": "BEKLIYOR", "score_raw": None, "score_since": None,
        "rsi": nan, "bb_percent": nan, "adx": nan, "rel_strength": nan,
        "day_stop": None, "day_target": None,
        "swing_stop": None, "swing_target": None,
        "volume_ratio": nan, "day_range_pos": nan, "vol20": nan,
    }


def _run_scan():
    """_scan_once()/_ensure_scanned_once()'in PAYLASTIGI gercek tarama
    govdesi - _scan_lock ZATEN alinmis olarak cagrilmali (bkz. cagiran
    taraflardaki yorumlar), burada TEKRAR kilit ALINMAZ (threading.Lock
    yeniden-girilebilir/reentrant DEGIL, ayni thread'de ikinci kez
    acquire() etmek kilitlenir/deadlock olur).

    BIST 30/100/300 sekmelerinin ortak veri havuzunu hazirlar - bkz.
    bist_scanner.py modul aciklamasi: BIST100 (BIST30'u da kapsar) +
    gunluk % degisime gore ilk TOP300_SIZE hisse, cakisanlar tekrar
    cekilmez. Her satir bist30/bist100 uyelik bayraklariyla etiketlenir -
    BIST 300 sekmesi ayrica bir bayrak gerektirmez, tum havuz zaten odur.

    Birlesik havuzun DISINDA kalan BIST hisseleri de (2026-11-03'ten
    itibaren) tabloda GORUNUR - market_data.fetch_all_bist_quotes() ile ucuza
    (~3 istek, 628 hisse icin TEK TEK istek ATILMADAN) cekilen sadece
    fiyat/gunluk% bilgisiyle bir "iskelet" satir olarak (bkz. _skeleton_row).
    Bu iskelet satirlar SADECE _state["rows"] / /api/rows'ta GORUNUR -
    log_signal_changes/log_score_history/run_paper_trading_cycle'a
    GONDERILMEZ (skoru olmayan bir satir uzerinde islem/log mantigi
    calistirmanin anlami yok, ayrica score_history'yi gereksiz buyutmemek
    icin bilincli bir ayrim)."""
    # Yahoo rate-limit duraklatmasi (bkz. bist_yahoo.py) surerken tarama
    # hic baslamaz - onceki tablo oldugu gibi kalir.
    yahoo.ensure_allowed()
    scan_started_at = time.time()
    bist30_symbols = {t.removesuffix(".IS") for t in market_data.BIST30_TICKERS}
    bist100_symbols = {t.removesuffix(".IS") for t in market_data.BIST100_TICKERS}

    top_gainers = market_data.fetch_top_gainers(market_data.TOP300_SIZE)
    # Acik sanal al-sat pozisyonlarinin ticker'lari HER ZAMAN havuza eklenir -
    # bunlar BIST100'de olmayabilir ve gunluk kazandiran listesinden (dinamik
    # BIST300) her an dusebilir (bir hisse sonsuza kadar "gunun en cok
    # kazandirani" olamaz). Eklenmezse o pozisyon bir sonraki dongude hic
    # fiyat/skor alamaz - run_paper_trading_cycle() o ticker'i rows icinde
    # bulamadigi icin stop/hedef/GUCLU_SAT kontrolu YAPILAMAZ, pozisyon
    # sonsuza kadar acik kalir (gercekten yasandi - bkz. USHOL, 2026-10-23).
    open_paper_tickers = [f"{p['ticker']}.IS" for p in paper_trading.get_paper_positions()]
    all_tickers = list(
        dict.fromkeys(market_data.BIST100_TICKERS + top_gainers + open_paper_tickers)
    )

    rows_by_ticker, _still_missing = market_data.fetch_with_retry(all_tickers) if all_tickers else ({}, [])
    missing_count = max(0, len(all_tickers) - len(rows_by_ticker))
    # Tarama sirasinda 429 geldiyse sonuc yarim kalmistir - elde onceki tam
    # tablo varsa o korunur (yarim tablo gosterilmez, skor gecmisi/sanal
    # al-sat yarim veriyle calismaz). Hic tablo yoksa (servis yeni basladi)
    # yarim da olsa elde ne varsa gosterilir.
    if yahoo.paused():
        with _state_lock:
            has_previous = bool(_state["rows"])
        if has_previous or not rows_by_ticker:
            raise yahoo.YahooPaused("tarama sirasinda Yahoo rate-limit - onceki tablo korunuyor")

    def _sort_key(row):
        daily = row["daily"]
        daily_sort = -daily if daily == daily else float("inf")
        return (indicators.SCORE_ORDER.get(row["score"], 3), daily_sort)

    # Hisse isaretleri (guvenilir/sikintili + not, bkz. CLAUDE.md "Hisse
    # isaretleri") - TEK bir bellek-ici cache okumasi, DB'ye GITMEZ. Hem
    # top_rows hem skeleton_rows icin kullanilir, run_paper_trading_cycle()
    # BUNDAN SONRA cagrildigi icin (asagida) "SIKINTILI" isaretli bir
    # hissenin otomatik alim disinda tutulmasi icin gereken veri satirlarda
    # ZATEN hazir olacak.
    ticker_flags = scanner.get_all_ticker_flags()

    top_rows = sorted(rows_by_ticker.values(), key=_sort_key)
    for row in top_rows:
        row["bist30"] = row["ticker"] in bist30_symbols
        row["bist100"] = row["ticker"] in bist100_symbols
        row["ticker_flag"], row["ticker_note"] = ticker_flags.get(row["ticker"], (None, None))

    if top_rows:
        scanner.log_signal_changes(top_rows)
        scanner.log_score_history(top_rows)
        try:
            paper_trading.run_paper_trading_cycle(top_rows)
        except Exception as e:
            # Sanal al-sat mantigindaki bir hata ana tarama/skor loglama
            # akisini ASLA bozmamali - kendi try/except'i icinde izole.
            print("Sanal al-sat (paper trading) hatasi:", e)
        _maybe_send_hourly_paper_report(top_rows)
        _maybe_send_weekly_paper_report()

    # Birlesik havuzun DISINDAKI hisseler - sadece GORUNUR olmalari icin
    # ucuz bir toplu fiyat taramasiyla (~3 istek) iskelet satirlar
    # eklenir. Hata/zaman asimi durumunda (bos liste donerse) tablo yine
    # eskisi gibi SADECE top_rows'u gosterir - bu katman BASARISIZ olsa
    # da ana tarama akisi bozulmaz.
    try:
        known_tickers = {r["ticker"] for r in top_rows}
        skeleton_rows = [
            _skeleton_row(q["ticker"], q["price"], q["daily"])
            for q in market_data.fetch_all_bist_quotes()
            if q["ticker"] not in known_tickers
        ]
        for row in skeleton_rows:
            row["bist30"] = row["ticker"] in bist30_symbols
            row["bist100"] = row["ticker"] in bist100_symbols
            row["ticker_flag"], row["ticker_note"] = ticker_flags.get(row["ticker"], (None, None))
    except Exception as e:
        print("Tam piyasa listesi (iskelet satirlar) hatasi:", e)
        skeleton_rows = []

    display_rows = sorted(top_rows + skeleton_rows, key=_sort_key)

    with _state_lock:
        _state["rows"] = [_row_to_json(r) for r in display_rows]
        _state["missing_count"] = missing_count
        _state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _state["last_scan_duration_seconds"] = time.time() - scan_started_at
        _state["last_scan_ticker_count"] = len(all_tickers)


def _scan_once():
    """_run_scan()'i _scan_lock ile sarar - _scan_loop()'un normal 5
    dakikalik dongusu bunu cagirir. _ensure_scanned_once() ise AYNI kilidi
    kendi tarafinda alip _run_scan()'i DOGRUDAN cagirir (bkz. orada) - bu
    fonksiyonu DEGIL, re-entrant olmayan kilidi iki kez almamak icin."""
    with _scan_lock:
        _run_scan()


# Sanal Al-Sat'in acik pozisyon K/Z durumunu saat basina BIR KEZ Telegram'a
# raporlamak icin - hangi saate ait rapor son gonderildi (ayni saat icinde
# BIST_REFRESH_SECONDS'ta bir tekrar tekrar gonderilmesin diye). Restart'ta
# None'a doner - bu yuzden her restart sonrasi ILK tarama dongusu (BIST
# aciksa) hemen bir rapor gonderir, bu BEKLENEN/zararsiz bir davranis (saat
# sayacini "kacirmamak" icin tekrar tekrar gondermekten cok daha az riskli).
_last_paper_report_hour_key = None


def _maybe_send_hourly_paper_report(rows) -> None:
    """BIST acik saatlerinde (scanner.is_market_open() - _ensure_scanned_once()'in
    piyasa kapaliyken yaptigi bir-kerelik kurtarma taramasinda rapor
    GONDERILMEZ, bu KASITLI) saat basina BIR KEZ paper_trading.send_paper_hourly_report()
    cagirir. _scan_once()'tan cagrilir, kendi try/except'i icinde - bir hata
    ana tarama/sanal al-sat akisini bozmamali."""
    global _last_paper_report_hour_key
    if not scanner.is_market_open():
        return
    # Ayarlar ekranindan kapatilabilir (2026-12-08) - kapaliyken saat
    # anahtari da ilerletilmez, ayar acilinca o saatin raporu yine gider.
    if not settings.is_hourly_report_enabled():
        return
    hour_key = datetime.now().strftime("%Y-%m-%d %H")
    if hour_key == _last_paper_report_hour_key:
        return
    _last_paper_report_hour_key = hour_key
    try:
        paper_trading.send_paper_hourly_report(rows)
    except Exception as e:
        print("Saatlik Sanal Al-Sat raporu hatasi:", e)


# Haftalik performans raporu (Sharpe/max drawdown/profit factor/BIST100
# alfasi - bkz. CLAUDE.md "Equity performans metrikleri"/"BIST100 benchmark
# karsilastirmasi") - saatlik raporla AYNI "hafta basina BIR KEZ" deseni,
# SADECE "saat" yerine ISO hafta anahtari (%G-%V) kullaniyor. Restart'ta
# None'a doner - bu yuzden her restart sonrasi (piyasa aciksa) ILK tarama
# hemen bir rapor gonderir, saatlik raporla AYNI BEKLENEN/zararsiz yan etki.
_last_paper_weekly_report_week_key = None


def _maybe_send_weekly_paper_report() -> None:
    """Haftanin ILK tarama dongusunde (piyasa aciksa) paper_trading.send_paper_weekly_report()
    cagirir - equity performans metrikleri rows'tan BAGIMSIZ (get_paper_summary()
    kendi icinde hesapliyor) oldugu icin, saatlik rapordan farkli olarak
    parametre ALMAZ."""
    global _last_paper_weekly_report_week_key
    if not scanner.is_market_open():
        return
    week_key = datetime.now().strftime("%G-%V")
    if week_key == _last_paper_weekly_report_week_key:
        return
    _last_paper_weekly_report_week_key = week_key
    try:
        paper_trading.send_paper_weekly_report()
    except Exception as e:
        print("Haftalik Sanal Al-Sat performans raporu hatasi:", e)


# Ardisik kac basarisiz _scan_once() denemesinden sonra Telegram'a bir
# saglik uyarisi gonderilsin - 3 x BIST_REFRESH_SECONDS (varsayilan 5dk) =
# ~15 dakika. Tek seferlik/gecici bir hata (ornegin anlik bir Yahoo
# zaman asimi) BUNU TETIKLEMEZ, sadece UST USTE basarisizlik tetikler -
# amac "servis sessizce veri cekmeyi durdurdu" durumunu yakalamak.
_SCAN_FAILURE_ALERT_THRESHOLD = 3
_scan_failure_count = 0
_scan_health_alert_sent = False  # esik asildiktan sonra TEK bir uyari gonderilsin, her dongude tekrar DEGIL


def _scan_loop():
    # BIST kapaliyken (hafta sonu / app_settings.json'daki BIST_MARKET_OPEN_*-
    # BIST_MARKET_CLOSE_* penceresi disinda) Yahoo'ya bos yere istek atmamak
    # icin _scan_once() hic cagrilmaz - dongu yine BIST_REFRESH_SECONDS'ta bir
    # "acik mi?" diye bakmaya devam eder, piyasa acilir acilmaz (en fazla
    # bir BIST_REFRESH_SECONDS gecikmeyle) tarama kendiliginden devam eder.
    # Market seridi (_market_scan_loop) buna TABI DEGIL - doviz/emtia/
    # kripto BIST disi saatlerde de islem goruyor.
    global _scan_failure_count, _scan_health_alert_sent
    while True:
        try:
            if scanner.is_market_open():
                _scan_once()
            _scan_failure_count = 0
            _scan_health_alert_sent = False
        except yahoo.YahooPaused as e:
            # Kendi kendine biten bir durum - saglik uyarisi sayacina girmez.
            print("BIST taramasi atlandi:", e)
        except Exception as e:
            print("Tarama hatasi:", e)
            _scan_failure_count += 1
            if _scan_failure_count >= _SCAN_FAILURE_ALERT_THRESHOLD and not _scan_health_alert_sent:
                notification.send_health_alert(
                    f"BIST tarama döngüsü {_scan_failure_count} kez üst üste başarısız oldu.\n"
                    f"Son hata: {e}"
                )
                _scan_health_alert_sent = True
        time.sleep(scanner.BIST_REFRESH_SECONDS)


# _scan_loop() piyasa kapaliyken (hafta sonu vb.) hic _scan_once() cagirmadigi
# icin, servis TAM OLARAK piyasa kapaliyken (re)baslatilirsa _state["rows"]
# ilk tarama yapilana kadar BOS kalirdi - piyasa acilana kadar (saatlerce)
# sayfada hic hisse gorunmezdi. Bunun yerine: ilk istek geldiginde (henuz
# hic tarama yapilmamissa) BIR KERELIK, piyasa saatinden BAGIMSIZ, anlik bir
# tarama tetiklenir - kullanici o an Yahoo'nun elindeki (piyasa kapaliysa
# son kapanis) veriyi gorur. _scan_loop() piyasa acilinca normal akisina
# (BIST_REFRESH_SECONDS'ta bir tazeleme) devam eder - bu fonksiyon SADECE
# "hic taranmamis" durumunu bir kez kurtarir, surekli calisan bir mekanizma
# DEGIL.
#
# 2026-11-03'te _scan_loop() ile PAYLASILAN _scan_lock kullanacak sekilde
# degistirildi (eskiden kendine ozel _ensure_scan_lock vardi - bu, SADECE
# birden fazla _ensure_scanned_once() cagrisini birbirine karsi korurdu,
# _scan_loop()'un KENDI ilk taramasina karsi HICBIR koruma saglamiyordu).
# Artik: _scan_lock halihazirda _scan_loop tarafindan tutuluyorsa, buradaki
# "with _scan_lock" BLOKE olup bekler - lock serbest kalinca (_scan_loop'un
# taramasi BITMIS olur) tekrar updated_at kontrolu yapilip YENIDEN tarama
# YAPILMAZ. Ayni anda PARALEL iki tarama (iki KAT Yahoo yuku) artik
# MUMKUN DEGIL.
def _ensure_scanned_once():
    with _state_lock:
        if _state["updated_at"] is not None:
            return
    with _scan_lock:
        with _state_lock:
            if _state["updated_at"] is not None:
                return  # lock'u beklerken (_scan_loop ya da baska bir istek) zaten tarandi
        _run_scan()


def _market_scan_once():
    # Duraklatma surerken serit son degerleriyle kalir (bos degerlerle ezilmez).
    if yahoo.paused():
        return
    market_indicators = market_data.fetch_market_indicators()
    with _market_lock:
        _market_state["indicators"] = market_indicators
        _market_state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _market_scan_loop():
    while True:
        try:
            _market_scan_once()
        except Exception as e:
            print("Piyasa gostergesi tarama hatasi:", e)
        time.sleep(scanner.BIST_REFRESH_SECONDS)


@app.route("/")
def index():
    return render_template(
        "index.html",
        refresh_seconds=scanner.BIST_REFRESH_SECONDS,
        title="BIST Momentum Scanner",
        logged_in=_is_logged_in(),
        admin_username=ADMIN_USERNAME,
    )


_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_WINDOW_SECONDS = 300  # 5 dakika
_login_attempts_lock = threading.Lock()
_login_attempts = {}  # ip -> (pencere_baslangici, basarisiz_deneme_sayisi)


def _login_rate_limited(ip: str) -> bool:
    """Tek admin hesabina karsi sinirsiz sifre denemesini (online brute-force)
    engellemek icin basit, bagimsizlik gerektirmeyen bir pencereli sayac -
    2026-11-02'deki guvenlik taramasinda eklendi. gunicorn tek worker (-w 1)
    ile calistigi icin bu bellek-ici dict process'ler arasinda bolunmuyor."""
    now = time.time()
    with _login_attempts_lock:
        entry = _login_attempts.get(ip)
        if entry is None:
            return False
        window_start, count = entry
        if now - window_start > _LOGIN_WINDOW_SECONDS:
            del _login_attempts[ip]
            return False
        return count >= _LOGIN_MAX_ATTEMPTS


def _record_login_failure(ip: str) -> None:
    now = time.time()
    with _login_attempts_lock:
        entry = _login_attempts.get(ip)
        if entry is None or now - entry[0] > _LOGIN_WINDOW_SECONDS:
            _login_attempts[ip] = (now, 1)
        else:
            _login_attempts[ip] = (entry[0], entry[1] + 1)


def _clear_login_failures(ip: str) -> None:
    with _login_attempts_lock:
        _login_attempts.pop(ip, None)


@app.route("/login", methods=["GET", "POST"])
def login():
    # Lokalde ADMIN_PASSWORD_HASH tanimli degilse (_LOCAL_AUTO_LOGIN) bu
    # sayfaya hic gelinmeden _is_logged_in() zaten True doner - ama direkt
    # /login'e gidilirse (ya da POST atilirsa, bos alanlarla dahi) yine
    # kullanici adi/sifre sormadan girisi tamamlar.
    if _LOCAL_AUTO_LOGIN:
        session.permanent = True
        session["logged_in"] = True
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        ip = request.remote_addr or "unknown"
        if _login_rate_limited(ip):
            error = "Çok fazla başarısız deneme yapıldı - birkaç dakika sonra tekrar deneyin."
            return render_template("login.html", error=error), 429
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if (
            ADMIN_PASSWORD_HASH
            and username == ADMIN_USERNAME
            and check_password_hash(ADMIN_PASSWORD_HASH, password)
        ):
            _clear_login_failures(ip)
            session.permanent = True
            session["logged_in"] = True
            return redirect(url_for("index"))
        _record_login_failure(ip)
        error = "Kullanıcı adı veya şifre hatalı."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.route("/api/admin/status")
@_login_required
def api_admin_status():
    """Yonetici Paneli popup'inin (bkz. _view_admin.html) tek veri kaynagi -
    gercek hesaplama/bicimlendirme mantigi admin.py'de (bkz. o dosyanin modul
    docstring'i - bist_web.py'den BILINCLI AYRI, projenin okunurlugu
    icin). Burada SADECE kendi bellek-ici state'imizi (_state/_scan_failure_count/
    _scan_health_alert_sent/_PROCESS_START_TIME) toplayip admin.build_admin_status()'a
    PARAMETRE olarak geciriyoruz - hicbir yeni Yahoo istegi/DB sorgusu YOK."""
    with _state_lock:
        state_snapshot = dict(_state)
    return jsonify(admin.build_admin_status(
        process_start_time=_PROCESS_START_TIME,
        scan_state=state_snapshot,
        scan_failure_count=_scan_failure_count,
        scan_health_alert_active=_scan_health_alert_sent,
        ai_status={**ia.get_status(), "usage": scanner.get_ai_usage_summary()},
    ))


@app.route("/api/admin/logs")
@_login_required
def api_admin_logs():
    """Yonetici Paneli'ndeki "Hata Logları" bolumunun tek veri kaynagi -
    gercek mantik admin.py: get_recent_error_logs()'ta (journalctl'e
    SSH'lamadan son hata satirlarini gorebilmek icin, bkz. CLAUDE.md "Hisse
    isaretleri"nden SONRAKI bolum). Lokal gelistirmede (systemd servisi
    DEGIL) journalctl olmadigi icin {"available": false, ...} donebilir -
    bu NORMAL, 500 hatasi DEGIL."""
    return jsonify(admin.get_recent_error_logs())


@app.route("/api/rows")
def api_rows():
    market = _resolve_scan_market()
    try:
        if market == "US":
            us_web.ensure_us_scanned_once(_scan_lock)
        else:
            _ensure_scanned_once()
    except yahoo.YahooPaused:
        # Hic taranmamis + Yahoo kisitli: elde ne varsa (bos olabilir) doner,
        # updated_at None kaldigi icin duraklatma bitince sonraki istek tarar.
        pass
    state, lock = _scan_state(market)
    with lock:
        state_copy = dict(state)
        rows = list(state_copy["rows"])
    if not _is_logged_in():
        rows = [_strip_signal_fields_from_row(r) for r in rows]
    state_copy["rows"] = rows
    return jsonify(state_copy)


@app.route("/api/ticker-flag/<ticker>", methods=["POST"])
@_login_required
def api_set_ticker_flag(ticker: str):
    """Bir hisseyi "Güvenilir"/"Sorunlu" olarak işaretler + istege bagli
    bir not ekler (2026-11-09'da eklendi, bkz. CLAUDE.md "Hisse işaretleri") -
    kullanıcının "bazı hisselerde sıkıntılar var, listede sıkıntılı ya da
    güvenilir olan hisseleri bilmem gerekiyor" isteği. body: {flag, note}.
    flag gecersizse (TICKER_FLAG_OPTIONS disinda) 400 - scanner.set_ticker_flag()'in
    sessiz elemesinden FARKLI olarak burada sıkı doğrulama var (kullanıcı
    yazım/entegrasyon hatasını fark etsin diye, settings.py'deki AYNI
    desen). note 250 karakteri asarsa 400. "Sorunlu" işareti
    run_paper_trading_cycle()'ın otomatik alımını DOĞRUDAN etkiler (bkz.
    orada) - bu endpoint'in KENDİSİ paper trading'e dokunmaz, sadece veriyi
    yazar."""
    ticker = ticker.strip().upper()
    market = _resolve_scan_market()
    data = request.get_json(silent=True) or {}
    flag = data.get("flag") or None
    note = (data.get("note") or "").strip() or None
    if flag is not None and flag not in scanner.TICKER_FLAG_OPTIONS:
        return jsonify({"error": f"flag için geçerli değerler: {', '.join(scanner.TICKER_FLAG_OPTIONS)} ya da boş"}), 400
    if note is not None and len(note) > scanner.TICKER_NOTE_MAX_LEN:
        return jsonify({"error": f"not en fazla {scanner.TICKER_NOTE_MAX_LEN} karakter olabilir"}), 400
    scanner.set_ticker_flag(_db_key(ticker, market), flag, note)
    # _state["rows"]'daki ilgili satiri da DOGRUDAN guncelliyoruz - degisiklik
    # bir sonraki tarama dongusunu (en fazla 5 dakika) beklemeden, HEMEN
    # bir sonraki /api/rows isteginde yansisin diye (scanner.set_ticker_flag()
    # SADECE kendi cache'ini/DB'yi gunceller, _state bist_web.py'de).
    state, lock = _scan_state(market)
    with lock:
        for r in state["rows"]:
            if r["ticker"] == ticker:
                r["ticker_flag"] = flag
                r["ticker_note"] = note
                break
    return jsonify({"status": "ok", "flag": flag, "note": note})


# Hisse yorumu (yapay zeka, 2026-12-10) - is mantigi backend/ia.py'de.
# Onbellek: (market, ticker) -> (taramanin updated_at'i, sonuc). Ayni hisse
# ayni tarama dongusu icinde tekrar istenirse API'ye GIDILMEZ (maliyet);
# tarama yenilenince (veri degisince) bir sonraki istek yeni yorum uretir.
# Basarisiz sonuclar onbellege yazilmaz. Ayni anahtar icin ayni anda gelen
# istekler tek bir API cagrisini bekler (_ai_comment_key_locks).
_ai_comment_cache = {}
_ai_comment_locks_guard = threading.Lock()
_ai_comment_key_locks = {}


@app.route("/api/ai-comment/<ticker>", methods=["POST"])
@_login_required
def api_ai_comment(ticker: str):
    """Secili hisse icin yapay zeka yorumu. POST (GET degil): her cagri
    ucretli bir API istegi tetikleyebildigi icin tarayici on-yuklemesi/
    linkten tetiklenmesin diye. ?market=US ile ABD."""
    ticker = ticker.strip().upper()
    market = _resolve_scan_market()
    # Diger /api/paper/* POST'lari gibi JSON zorunlu - cross-site form POST'u
    # (CSRF) ile ucretli bir cagri tetiklenemesin diye (bkz. CLAUDE.md
    # "Guvenlik sikilastirmalari").
    if not request.is_json:
        return jsonify({"error": "Content-Type application/json olmalı"}), 415
    if not ia.is_available():
        return jsonify({"error": "Yapay zeka paketi (anthropic) sunucuda kurulu değil."}), 503

    state, lock = _scan_state(market)
    with lock:
        updated_at = state.get("updated_at")
        row = next((dict(r) for r in state["rows"] if r["ticker"] == ticker), None)
    if row is None or row.get("score") in (None, "BEKLIYOR"):
        return jsonify({"error": "Bu hisse için henüz skor/indikatör verisi yok, yorum üretilemez."}), 400

    key = (market, ticker)
    with _ai_comment_locks_guard:
        key_lock = _ai_comment_key_locks.setdefault(key, threading.Lock())
    db_key = _db_key(ticker, market)
    with key_lock:
        cached = _ai_comment_cache.get(key)
        if cached and cached[0] == updated_at:
            return jsonify({**cached[1], "cached": True})
        # Restart sonrasi bellek-ici onbellek bos - ayni tarama verisi icin
        # zaten kaydedilmis bir yorum varsa API'ye tekrar gidilmez.
        saved = scanner.get_latest_ai_comment(db_key)
        if saved and updated_at and saved["scan_updated_at"] == updated_at:
            return jsonify({**_saved_ai_comment_json(saved), "cached": True})

        history_cutoff = (datetime.now() - timedelta(days=ia.HISTORY_DAYS + 5)).strftime("%Y-%m-%d 00:00:00")
        history_rows = scanner.get_score_history(db_key, history_cutoff)
        result = ia.generate_stock_comment(row, market, history_rows)
        if not result["ok"]:
            return jsonify({"error": result["error"]}), 502
        try:
            scanner.save_ai_comment(db_key, result, updated_at)
        except Exception as e:  # kayit hatasi yorumu kullanicidan esirgemesin
            print(f"AI yorumu kaydedilemedi hatasi: {e}")
        _ai_comment_cache[key] = (updated_at, result)
        return jsonify({**result, "cached": False})


def _saved_ai_comment_json(saved: dict) -> dict:
    return {"ok": True, "text": saved["text"], "model": saved["model"],
            "generated_at": saved["timestamp"], "disclaimer": ia.DISCLAIMER}


@app.route("/api/ai-comment/<ticker>", methods=["GET"])
@_login_required
def api_ai_comment_latest(ticker: str):
    """Hissenin en son kaydedilmis yorumu - API'ye (ucretli) GITMEZ, sadece
    DB'den okur. Yan panel hisse secilince bunu gosterir; 'stale' True ise
    yorum daha eski bir tarama verisinden uretilmistir."""
    ticker = ticker.strip().upper()
    market = _resolve_scan_market()
    saved = scanner.get_latest_ai_comment(_db_key(ticker, market))
    if not saved:
        return jsonify({"comment": None})
    state, lock = _scan_state(market)
    with lock:
        updated_at = state.get("updated_at")
    return jsonify({"comment": {**_saved_ai_comment_json(saved),
                                "stale": saved["scan_updated_at"] != updated_at}})


@app.route("/api/market-indicators")
def api_market_indicators():
    with _market_lock:
        return jsonify(dict(_market_state))


# /api/history ve /api/indicators AYNI ticker icin ayri ayri Yahoo istegi
# atmasin diye paylasilan HAM (DataFrame) onbellek - ikisi de 1 yillik veriyi
# (asagidaki CHART_RANGE_TRADING_DAYS'in en genis araligi olan "1y" DAHIL,
# indikatorlerin isinma penceresi de bu sayede her aralik icin yeterli) TEK
# bir Yahoo cagrisindan paylasir. Frontend ikisini neredeyse AYNI ANDA
# (Promise.all) istedigi icin per-ticker kilit de var: ilk istek Yahoo'ya
# gider, es zamanli ikinci istek kilidi bekleyip onbellekten okur - ikisi de
# ayri ayri Yahoo'ya gitmesin diye.
#
# 2026-12-09: onbellek bist_yahoo.history_cache'e tasindi - tarama da her
# hisse icin cektigi mumu oraya yaziyor, bu yuzden havuzdaki hisselerde
# grafik acmak Yahoo'ya hic istek atmaz. TTL 2 tarama araligi: tarama her
# BIST_REFRESH_SECONDS + tarama suresi (1-2 dk) bir tazeledigi icin, normal
# TTL'le taramanin yazdigi veri bir sonraki tarama bitmeden bayatlardi.
_raw_history_cache = yahoo.history_cache  # Yahoo sembolu -> (fetched_at, DataFrame, closed_at_fetch)
_raw_history_locks = {}
_raw_history_locks_guard = threading.Lock()
RAW_HISTORY_CACHE_TTL = 2 * scanner.BIST_REFRESH_SECONDS

# Piyasa kapaliyken onbellek (2026-12-09): gece 06:43'te HLT grafigi acilinca
# Yahoo "Too Many Requests" dondu - tarama donguleri o saatte zaten istek
# atmiyordu, istegi grafik endpoint'i atti. Piyasa KAPALIYKEN cekilen gunluk
# veri piyasa yeniden acilana kadar degismez, bu yuzden o veri 5 dakikada
# bir degil, arada bir seans ACILMADIGI surece onbellekten verilir. Seans
# acilip acilmadigi bu adimla ornekleniyor - en kisa seans (ABD, 6.5 saat)
# bu adimdan cok daha uzun oldugu icin hicbir seans kacirilmaz.
_MARKET_OPEN_SAMPLE_SECONDS = 30 * 60


def _is_market_open_at(market: str, ts: float) -> bool:
    # BIST'in is_market_open()'i naif yerel saat bekler, ABD'ninki naif saati
    # yerel kabul edip New York'a cevirir - ikisine de ayni naif deger verilir.
    moment = datetime.fromtimestamp(ts)
    return us_market.is_us_market_open(moment) if market == "US" else scanner.is_market_open(moment)


def _market_opened_between(market: str, start_ts: float, end_ts: float) -> bool:
    ts = start_ts
    while ts < end_ts:
        if _is_market_open_at(market, ts):
            return True
        ts += _MARKET_OPEN_SAMPLE_SECONDS
    return _is_market_open_at(market, end_ts)


def _raw_history_fresh(cached, market: str) -> bool:
    fetched_at, _hist, closed_at_fetch = cached
    now = time.time()
    if now - fetched_at < RAW_HISTORY_CACHE_TTL:
        return True
    # Piyasa ACIKKEN cekilen veri (son mum henuz kesinlesmemis) normal TTL'e
    # tabi - sadece kapaliyken cekilen ve o zamandan beri seans acilmamis
    # veri uzun sure gecerli.
    return closed_at_fetch and not _market_opened_between(market, fetched_at, now)


_YAHOO_PAUSED_MESSAGE = "Yahoo geçici olarak istekleri kısıtladı, birkaç dakika sonra tekrar deneyin."


def _get_raw_history(ticker: str, market: str = "BIST"):
    # ABD hisseleri Yahoo'da soneksiz (AAPL), BIST'te ".IS" - onbellek anahtari
    # da Yahoo sembolu (iki piyasanin ayni kodu ayni girdiyi paylasmasin).
    yahoo_ticker = ticker if market == "US" else f"{ticker}.IS"
    ticker = yahoo_ticker
    cached = _raw_history_cache.get(ticker)
    if cached and _raw_history_fresh(cached, market):
        return cached[1]

    with _raw_history_locks_guard:
        lock = _raw_history_locks.setdefault(ticker, threading.Lock())

    with lock:
        cached = _raw_history_cache.get(ticker)
        if cached and _raw_history_fresh(cached, market):
            return cached[1]
        # Rate-limit duraklatmasi surerken Yahoo'ya gidilmez: eski veri varsa
        # o, yoksa YahooPaused (endpoint 503 + aciklayici mesaj doner).
        if yahoo.paused():
            if cached:
                return cached[1]
            yahoo.ensure_allowed()
        fetched_at = time.time()
        try:
            hist = yf.Ticker(yahoo_ticker).history(period="1y", interval="1d", auto_adjust=False)
        except Exception as e:
            yahoo.note_error(e)
            # Yahoo hata verirse (rate-limit vb.) elde eski veri varsa 502
            # yerine o gosterilir - onbellek GUNCELLENMEZ, sonraki istek
            # tekrar dener.
            if cached:
                print(f"_get_raw_history({ticker}) Yahoo hatasi, eski veri kullaniliyor:", e)
                return cached[1]
            raise
        if hist.empty and cached:
            return cached[1]
        # Bos sonuc (yfinance bazen hata yerine bos DataFrame dondurur) uzun
        # sureli onbellege ALINMAZ - normal TTL ile tekrar denenir.
        if hist.empty:
            _raw_history_cache[ticker] = (fetched_at, hist, False)
        else:
            yahoo.store_history(ticker, hist, market_open=_is_market_open_at(market, fetched_at))
        return hist


# Grafik zaman araligi secici (1A/3A/6A/1Y, 2026-11-04'te eklendi) - mum
# COZUNURLUGU hep gunluk kalir, SADECE gorunen pencere genisler/daralir
# (TradingView/Yahoo'nun standart "1A 3A 6A 1Y" butonlari gibi - gercek
# aylik/ceyreklik RESAMPLE edilmis mum DEGIL, kullaniciyla konusulup
# netlestirildi). Islem gunu sayilari bist_scanner.py'deki
# MONTHLY_LOOKBACK_DAYS/YEARLY_LOOKBACK_DAYS'ten ("~1 ay = 21 islem gunu"
# kurali) turetildi - ayri bir sabit uydurulmadi, tutarlilik icin oradaki
# tanimlar carpilarak kullanildi. _get_raw_history() artik HER ZAMAN 1
# yillik veri cektigi icin (yukarida) bu dort aralik da EK bir Yahoo istegi
# GEREKTIRMEZ - sadece ayni DataFrame'den farkli uzunlukta bir dilim alinir.
CHART_RANGE_TRADING_DAYS = {
    "1m": market_data.MONTHLY_LOOKBACK_DAYS,
    "3m": market_data.MONTHLY_LOOKBACK_DAYS * 3,
    "6m": market_data.MONTHLY_LOOKBACK_DAYS * 6,
    "1y": market_data.YEARLY_LOOKBACK_DAYS,
}
CHART_RANGE_DEFAULT = "3m"


def _resolve_chart_range() -> str:
    """?range= query parametresini okur - gecersiz/eksik bir deger (veya hic
    gonderilmemesi, eski/once yuklenmis bir sayfa) sessizce varsayilana (3A)
    duser, hataya yol acmaz. Sadece bir dict key kontrolu - enjeksiyon riski
    yok."""
    range_key = request.args.get("range", CHART_RANGE_DEFAULT)
    return range_key if range_key in CHART_RANGE_TRADING_DAYS else CHART_RANGE_DEFAULT


@app.route("/api/history/<ticker>")
def api_history(ticker: str):
    """Verilen (soneksiz) ticker icin gunluk mum verisini dondurur - ?range=
    ile 1A/3A/6A/1Y araliklari secilebilir (varsayilan 3A, bkz.
    CHART_RANGE_TRADING_DAYS). orn. /api/history/AKBNK?range=1y -> AKBNK.IS
    icin 1 yillik OHLC. Ham veri /api/indicators ile paylasilir (bkz.
    _get_raw_history) - ayri bir Yahoo istegi yapmaz."""
    range_key = _resolve_chart_range()
    market = _resolve_scan_market()
    cache_key = ("history", market, ticker, range_key)
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached)

    try:
        hist = _get_raw_history(ticker, market)
    except yahoo.YahooPaused:
        return jsonify({"error": _YAHOO_PAUSED_MESSAGE}), 503
    except Exception as e:
        # Ham exception metni (Yahoo/yfinance ic detaylari) istemciye
        # sizdirilmiyor - sadece sunucu logunda tutulur (2026-11-02, guvenlik
        # taramasi bulgusu).
        print(f"api_history({ticker}) hatasi:", e)
        return jsonify({"error": "veri alınamadı"}), 502
    if hist.empty:
        return jsonify(_cache_set(cache_key, []))
    recent = hist.tail(CHART_RANGE_TRADING_DAYS[range_key])
    candles = [
        {
            "time": idx.strftime("%Y-%m-%d"),
            "open": float(row["Open"]),
            "high": float(row["High"]),
            "low": float(row["Low"]),
            "close": float(row["Close"]),
        }
        for idx, row in recent.iterrows()
    ]
    return jsonify(_cache_set(cache_key, candles))


# Skor Gecmisi de bir "sinyal" bilgisi kaynagi sayilir (2026-11-04'te
# kullanici istegiyle netlestirildi, bkz. CLAUDE.md "Sinyal bilgisi artik
# login olmayan..."): LOGIN OLANA gun siniri YOK (TUM gecmis, DB'de ne kadar
# varsa - pratikte bist_backfill_daily.py'nin BACKFILL_DAYS'ina, varsayilan
# 365, kadar). LOGIN OLMAYANA ise SADECE son SCORE_HISTORY_WINDOW_DAYS_GUEST
# (5) gun gosterilir.
SCORE_HISTORY_WINDOW_DAYS_GUEST = 5
_SCORE_HISTORY_NO_LIMIT_TS = "1970-01-01 00:00:00"  # login olana "tum gecmis" icin alt sinir


@app.route("/api/score-history/<ticker>")
def api_score_history(ticker: str):
    """Verilen ticker icin skor gecmisini dondurur: once (varsa) GUNLUK
    backfill kayitlari (canli logun BASLAMADIGI eski tarihler icin,
    source="backfill" ile isaretli), sonra HER dongudeki (5 dk) ham canli
    kayit (source="live"). Gunluk sekmesi ikisini birlikte kullanir;
    Saatlik/5-Dakikalik sekmeleri sadece canli (gercek gun-ici
    granulariteli) kayitlari kullanir - bkz. templates/_view_graphic.html
    renderScoreHistory().

    Login durumuna gore PENCERE FARKLI (yukaridaki SCORE_HISTORY_WINDOW_DAYS_GUEST
    aciklamasina bkz.) - bu yuzden cache_key login durumunu da icerir, aksi
    halde login olan/olmayan AYNI onbellek girdisini paylasip biri digerinin
    (yanlis pencereli) sonucunu CHART_CACHE_TTL suresince gorebilirdi.

    Veri scanner.get_score_history() uzerinden (ticker, timestamp)
    indeksli bir SQLite sorgusuyla okunur - eskiden bellek ici bir
    index'ten okunurdu (canli CSV milyonlarca satira ciktiginda dosyayi
    bastan taramak grafigi saniyelerce yavaslatiyordu), artik ne dosya
    taramasi ne de tam tabloyu belleğe yukleme gerekiyor."""
    logged_in = _is_logged_in()
    market = _resolve_scan_market()
    cache_key = ("score-history", market, ticker, logged_in)
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached)

    if logged_in:
        cutoff_ts = _SCORE_HISTORY_NO_LIMIT_TS
    else:
        cutoff_ts = (datetime.now() - timedelta(days=SCORE_HISTORY_WINDOW_DAYS_GUEST)).strftime("%Y-%m-%d 00:00:00")
    rows = scanner.get_score_history(_db_key(ticker, market), cutoff_ts)

    live_rows = [r for r in rows if r["source"] == "live"]
    backfill_rows = [r for r in rows if r["source"] == "backfill"]

    # Canli log hangi tarihten itibaren basliyorsa, backfill sadece ONDAN
    # ONCEKI gunleri doldurur - ayni gun icin iki kaynak cakismasin diye.
    live_start_date = min((r["timestamp"][:10] for r in live_rows), default=None)
    if live_start_date:
        backfill_rows = [r for r in backfill_rows if r["timestamp"][:10] < live_start_date]

    events = [
        {"time": r["timestamp"], "score_raw": r["score_raw"], "score": r["score"], "price": r["price"], "source": r["source"]}
        for r in (backfill_rows + live_rows)
    ]
    return jsonify(_cache_set(cache_key, events))


@app.route("/api/indicators/<ticker>")
def api_indicators(ticker: str):
    """Verilen (soneksiz) ticker icin EMA9/21, MACD, RSI ve Bollinger
    Bantlarinin zaman serisini dondurur - grafikte istege bagli acilir/kapanir
    indikator katmanlari icin. ?range= ile api_history() ile AYNI 1A/3A/6A/1Y
    araligi secilebilir (varsayilan 3A) - indikatorler HER ZAMAN 1 yillik ham
    veriden (bkz. _get_raw_history) hesaplanir, SADECE yanit secilen aralaga
    kirpilir; boylece en genis aralikta (1Y) bile indikatorlerin basinda
    isinma payi eksikligi olmaz. Ham veri /api/history ile paylasilir - ayri
    bir Yahoo istegi yapmaz."""
    range_key = _resolve_chart_range()
    market = _resolve_scan_market()
    cache_key = ("indicators", market, ticker, range_key)
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(_strip_signal_fields_from_indicators(cached))

    try:
        hist = _get_raw_history(ticker, market)
    except yahoo.YahooPaused:
        return jsonify({"error": _YAHOO_PAUSED_MESSAGE}), 503
    except Exception as e:
        print(f"api_indicators({ticker}) hatasi:", e)
        return jsonify({"error": "veri alınamadı"}), 502
    if hist.empty:
        return jsonify(_cache_set(cache_key, {}))

    closes = hist["Close"]
    ema9, ema21 = indicators.ema_series_pair(closes)
    rsi_vals = indicators.rsi_series(closes)
    macd_line, macd_sig, macd_hist = indicators.macd_series(closes)
    bb_upper, bb_mid, bb_lower = indicators.bollinger_bands_series(closes)
    dates = [idx.strftime("%Y-%m-%d") for idx in hist.index]
    range_days = CHART_RANGE_TRADING_DAYS[range_key]

    def _series(values):
        trimmed = values.tail(range_days)
        trimmed_dates = dates[-len(trimmed):]
        return [
            {"time": t, "value": None if v != v else float(v)}
            for t, v in zip(trimmed_dates, trimmed)
        ]

    full_data = _cache_set(
        cache_key,
        {
            "ema9": _series(ema9),
            "ema21": _series(ema21),
            "rsi": _series(rsi_vals),
            "macd": _series(macd_line),
            "macd_signal": _series(macd_sig),
            "macd_hist": _series(macd_hist),
            "bb_upper": _series(bb_upper),
            "bb_mid": _series(bb_mid),
            "bb_lower": _series(bb_lower),
        },
    )
    return jsonify(_strip_signal_fields_from_indicators(full_data))


def _resolve_paper_market() -> str:
    """Sanal Al-Sat'in BIST/USD sekmesi (2026-12-08) - ?market= ya da JSON
    body'deki "market" alani. Gecersiz/eksikse sessizce BIST'e duser."""
    market = request.args.get("market")
    if market is None and request.is_json:
        market = (request.get_json(silent=True) or {}).get("market")
    market = (market or "BIST").upper()
    return market if market in paper_trading.PAPER_MARKETS else "BIST"


@app.route("/api/paper/summary")
@_login_required
def api_paper_summary():
    """Sanal al-sat hesabinin ozeti: nakit, equity, toplam/gerceklesmis/
    gerceklesmemis K-Z, kazanma orani. bkz. paper_trading.run_paper_trading_cycle()."""
    return jsonify(paper_trading.get_paper_summary(_resolve_paper_market()))


@app.route("/api/paper/positions")
@_login_required
def api_paper_positions():
    """Su an acik olan sanal pozisyonlar - guncel fiyat/K-Z, son taramanin
    _state['rows']'u ile (ekstra Yahoo istegi olmadan) zenginlestirilir.
    Skor/Skor Zamani da (2026-11-09'da eklendi, kullanici istegi: "sanal al
    sat kisminda alinmis olan hisselerin yaninda skorlar da gorunsun") AYNI
    _state['rows']'tan - rows zaten log_score_history()'den GECTIGI icin her
    satirda row["score"]/row["score_since"] hazir, EK bir Yahoo/DB sorgusu
    GEREKMEZ. Bu endpoint zaten @_login_required oldugu icin (sadece login
    olan - tek admin hesabi - gorebilir) ayrica bir sinyal-bilgisi gizleme
    katmani GEREKMIYOR (bkz. CLAUDE.md "Sinyal bilgisi artik login olmayan
    kullaniciya gosterilmiyor" - o politika zaten login-only endpoint'leri
    kapsamiyor)."""
    market = _resolve_paper_market()
    positions = paper_trading.get_paper_positions(market)
    # USD pozisyonlari ABD taramasinin satirlariyla zenginlestirilir (2026-12-08).
    state, lock = _scan_state("US" if market == "USD" else "BIST")
    with lock:
        rows_for_market = list(state["rows"])
        price_by_ticker = {r["ticker"]: r["price"] for r in rows_for_market}
        score_by_ticker = {r["ticker"]: r.get("score") for r in rows_for_market}
        score_since_by_ticker = {r["ticker"]: r.get("score_since") for r in rows_for_market}
        daily_pct_by_ticker = {r["ticker"]: r.get("daily") for r in rows_for_market}

    enriched = []
    for pos in positions:
        current_price = price_by_ticker.get(pos["ticker"])
        pnl = None
        pnl_pct = None
        if current_price is not None and current_price == current_price:
            pnl = (current_price - pos["entry_price"]) * pos["shares"]
            if pos["allocation"]:
                pnl_pct = pnl / pos["allocation"] * 100.0
        enriched.append({
            **pos,
            "current_price": current_price,
            "unrealized_pnl": pnl,
            "unrealized_pnl_pct": pnl_pct,
            "score": score_by_ticker.get(pos["ticker"]),
            "score_since": score_since_by_ticker.get(pos["ticker"]),
            # BIST'teki gunluk % degisim (ana tablonun "Gunluk" sutunuyla AYNI
            # alan, row["daily"]) - 2026-11-10'da eklendi, kullanici istegi:
            # "manuel takip ve acik pozisyonda bistteki gunluk kazandirma
            # oranini da ekle". _state["rows"]'tan, EK bir Yahoo/DB sorgusu YOK.
            "daily_pct": daily_pct_by_ticker.get(pos["ticker"]),
        })
    return jsonify(enriched)


@app.route("/api/paper/trades")
@_login_required
def api_paper_trades():
    """Kapanmis sanal islemler (en yeni once)."""
    return jsonify(paper_trading.get_paper_trades(market=_resolve_paper_market()))


@app.route("/api/paper/trades/<int:trade_id>/note", methods=["POST"])
@_login_required
def api_paper_trade_note(trade_id: int):
    """Kapanan bir islemin aciklama notunu gunceller (2026-11-05'te eklendi)
    - body {note}, en fazla paper_trading.PAPER_TRADE_NOTE_MAX_LEN (250) karakter.
    Bos string/eksik alan notu SILER (kullanici onceden yazdigi notu
    kaldirmak isteyebilir)."""
    data = request.get_json(silent=True) or {}
    note = (data.get("note") or "").strip()
    if len(note) > paper_trading.PAPER_TRADE_NOTE_MAX_LEN:
        return jsonify({"error": f"açıklama en fazla {paper_trading.PAPER_TRADE_NOTE_MAX_LEN} karakter olabilir"}), 400
    updated = paper_trading.set_paper_trade_note(trade_id, note or None)
    if not updated:
        return jsonify({"error": "işlem bulunamadı (ya da henüz açık)"}), 404
    return jsonify({"status": "ok", "note": note})


# Equity grafigi zaman araligi secici (1A/3A/6A/1Y, 2026-11-04'te eklendi) -
# mum grafiginin CHART_RANGE_TRADING_DAYS'inden FARKLI olarak burada ISLEM
# GUNU degil TAKVIM GUNU sayiliyor - equity verisi gun-ici (5 dakikalik)
# granularitede surekli biriktigi icin "islem gunu" kavrami burada anlamli
# degil (candlestick'te oldugu gibi "tail(N)" ile satir kesmek de islemiyor,
# cunku piyasa kapaliyken/hafta sonu HIC satir eklenmiyor - bu yuzden tarih
# bazli bir cutoff kullanilir, bkz. SCORE_HISTORY_WINDOW_DAYS_GUEST ile AYNI
# desen). Varsayilan "1A" (3A DEGIL) - kullanici istegiyle, ana grafikten
# BILEREK farkli secildi.
PAPER_EQUITY_RANGE_DAYS = {"1m": 30, "3m": 90, "6m": 180, "1y": 365}
PAPER_EQUITY_RANGE_DEFAULT = "1m"


def _resolve_paper_equity_range() -> str:
    """?range= query parametresini okur - gecersiz/eksikse sessizce
    varsayilana (1A) duser, hataya yol acmaz."""
    range_key = request.args.get("range", PAPER_EQUITY_RANGE_DEFAULT)
    return range_key if range_key in PAPER_EQUITY_RANGE_DAYS else PAPER_EQUITY_RANGE_DEFAULT


@app.route("/api/paper/equity")
@_login_required
def api_paper_equity():
    """Sanal hesabin equity (nakit + acik pozisyon degeri) gecmisi - Sanal
    Al-Sat panelindeki equity egrisi grafigi icin (2026-11-04'te GERI
    EKLENDI, bkz. CLAUDE.md "Olu kod taramasi #2" - bu route + scanner.
    get_paper_equity_history() daha once hic kullanilmadigi icin
    kaldirilmisti, simdi grafik ekleniyor). ?range= ile 1A/3A/6A/1Y araligi
    secilebilir (varsayilan 1A, bkz. PAPER_EQUITY_RANGE_DAYS). Gunluk/saatlik
    gruplama (Skor Gecmisi'yle AYNI desen) YAPILMAZ - veri zaten gun-ici
    granularitede, ham olarak donulur."""
    range_key = _resolve_paper_equity_range()
    days = PAPER_EQUITY_RANGE_DAYS[range_key]
    cutoff_ts = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    return jsonify(paper_trading.get_paper_equity_history(cutoff_ts, _resolve_paper_market()))


@app.route("/api/paper/cash", methods=["POST"])
@_login_required
def api_paper_set_cash():
    """Sanal nakti elle istenen tutara ayarlar - kullanici Sanal Al-Sat
    panelinden duzenleyebiliyor."""
    data = request.get_json(silent=True) or {}
    try:
        amount = float(data.get("amount"))
    except (TypeError, ValueError):
        return jsonify({"error": "geçerli bir tutar (amount) gerekli"}), 400
    if amount < 0:
        return jsonify({"error": "tutar negatif olamaz"}), 400
    paper_trading.set_paper_cash(amount, _resolve_paper_market())
    return jsonify({"status": "ok", "cash": amount})


@app.route("/api/paper/max-positions", methods=["POST"])
@_login_required
def api_paper_set_max_positions():
    """Maksimum acik pozisyon slotunu elle degistirir (2026-11-06'da
    eklendi, bkz. CLAUDE.md) - eskiden sabit 5'ti. paper_trading.set_paper_max_positions()
    degeri PAPER_MAX_POSITIONS_MIN..MAX (1..50) araligina sinirlar."""
    data = request.get_json(silent=True) or {}
    try:
        n = int(data.get("max_positions"))
    except (TypeError, ValueError):
        return jsonify({"error": "geçerli bir pozisyon sayısı (max_positions) gerekli"}), 400
    if not (paper_trading.PAPER_MAX_POSITIONS_MIN <= n <= paper_trading.PAPER_MAX_POSITIONS_MAX):
        return jsonify({
            "error": f"pozisyon sayısı {paper_trading.PAPER_MAX_POSITIONS_MIN} ile {paper_trading.PAPER_MAX_POSITIONS_MAX} arasında olmalı"
        }), 400
    paper_trading.set_paper_max_positions(n, _resolve_paper_market())
    return jsonify({"status": "ok", "max_positions": n})


@app.route("/api/settings/criteria", methods=["GET", "POST"])
@_login_required
def api_settings_criteria():
    """Ayarlar ekraninin (frontend/templates/_view_settings.html) backend
    ucu - otomatik alim/satimi VE (BAGIMSIZ, bkz. CLAUDE.md) Telegram SKOR
    sinyali bildirimini tetikleyen kriter kumelerini okur/yazar. Is mantigi
    settings.py'de (bkz. o dosyanin modul docstring'i - bist_scanner.py'den
    BILEREK AYRI).

    GET: settings.get_paper_criteria()'yi dondurur.
    POST: Body {"buy": [...], "sell": [...], "notify": [...], "index_scope": "..."} -
    her liste kendi gecerli kumesine (settings.PAPER_*_CRITERIA_OPTIONS) gore
    dogrulanir, gecersiz bir etiket iceren liste 400 doner (settings.py'nin
    kendi SESSIZCE elemesinden farkli olarak burada SIKI dogrulama -
    kullanici yazim hatasini fark etsin). "notify"/"index_scope" ALANLARI
    OPSIYONEL - hic gonderilmezse (None) ilgili DB sutununa dokunulmaz,
    SADECE gonderilenler guncellenir. Bos liste (hicbir etiket secilmemis)
    buy/sell/notify icin GECERLI bir secim - o yonde otomatik islem/bildirim
    tamamen durur, bu kullanicinin kendi karari. "index_scope" (BIST30/
    BIST100/ALL, 2026-11-18'de eklendi, bkz. CLAUDE.md "Endeks kapsami")
    HEM Telegram SKOR sinyali bildirimini HEM otomatik YENI alim adayligini
    filtreler - zaten acik bir pozisyonun satisini ETKILEMEZ."""
    if request.method == "GET":
        return jsonify(settings.get_paper_criteria())

    data = request.get_json(silent=True) or {}
    buy = data.get("buy")
    sell = data.get("sell")
    notify = data.get("notify")
    index_scope = data.get("index_scope")
    hourly_report = data.get("hourly_report")
    if hourly_report is not None and not isinstance(hourly_report, bool):
        return jsonify({"error": "hourly_report alanı true/false olmalı"}), 400
    bist_auto = data.get("bist_auto_enabled")
    if bist_auto is not None and not isinstance(bist_auto, bool):
        return jsonify({"error": "bist_auto_enabled alanı true/false olmalı"}), 400
    # ABD (USD hesabi) ayarlari - 2026-12-08, opsiyonel.
    us_auto = data.get("us_auto_enabled")
    if us_auto is not None and not isinstance(us_auto, bool):
        return jsonify({"error": "us_auto_enabled alanı true/false olmalı"}), 400
    us_index_scope = data.get("us_index_scope")
    if us_index_scope is not None and us_index_scope not in settings.US_INDEX_SCOPE_OPTIONS:
        return jsonify({
            "error": f"us_index_scope için geçerli değerler: {', '.join(settings.US_INDEX_SCOPE_OPTIONS)}"
        }), 400
    if not isinstance(buy, list) or not isinstance(sell, list):
        return jsonify({"error": "buy ve sell alanları liste olmalı"}), 400
    if notify is not None and not isinstance(notify, list):
        return jsonify({"error": "notify alanı liste olmalı"}), 400
    if any(b not in settings.PAPER_BUY_CRITERIA_OPTIONS for b in buy):
        return jsonify({
            "error": f"buy için geçerli değerler: {', '.join(settings.PAPER_BUY_CRITERIA_OPTIONS)}"
        }), 400
    if any(s not in settings.PAPER_SELL_CRITERIA_OPTIONS for s in sell):
        return jsonify({
            "error": f"sell için geçerli değerler: {', '.join(settings.PAPER_SELL_CRITERIA_OPTIONS)}"
        }), 400
    if notify is not None and any(n not in settings.PAPER_NOTIFY_CRITERIA_OPTIONS for n in notify):
        return jsonify({
            "error": f"notify için geçerli değerler: {', '.join(settings.PAPER_NOTIFY_CRITERIA_OPTIONS)}"
        }), 400
    if index_scope is not None and index_scope not in settings.PAPER_INDEX_SCOPE_OPTIONS:
        return jsonify({
            "error": f"index_scope için geçerli değerler: {', '.join(settings.PAPER_INDEX_SCOPE_OPTIONS)}"
        }), 400
    settings.set_paper_buy_criteria(buy)
    settings.set_paper_sell_criteria(sell)
    if notify is not None:
        settings.set_paper_notify_criteria(notify)
    if index_scope is not None:
        settings.set_index_scope(index_scope)
    if hourly_report is not None:
        settings.set_hourly_report_enabled(hourly_report)
    if bist_auto is not None:
        settings.set_bist_auto_enabled(bist_auto)
    if us_auto is not None:
        settings.set_us_auto_enabled(us_auto)
    if us_index_scope is not None:
        settings.set_us_index_scope(us_index_scope)
    return jsonify({
        "status": "ok", "buy": buy, "sell": sell, "notify": notify,
        "index_scope": index_scope, "hourly_report": hourly_report,
    })


@app.route("/api/paper/reset", methods=["POST"])
@_login_required
def api_paper_reset():
    """Sanal al-sat'i tamamen sifirlar - body {amount} ARTIK OPSIYONEL
    (2026-11-12'de degisti, kullanici istegi: "herseyi sifirladigimizda
    otomatik olarak nakit girmesine gerek yok"): verilirse (gecerli,
    sifirdan buyuk bir sayi olmak sartiyla) baslangic nakti o degere
    ayarlanir; verilmezse/bossa MEVCUT cash/starting_balance'a HIC
    DOKUNULMAZ (bkz. paper_trading.reset_paper_trading). Onay (emin misin +
    yazili onay metni) frontend'de zaten alinmis olmali, bu endpoint
    dogrudan uygular."""
    data = request.get_json(silent=True) or {}
    raw_amount = data.get("amount")
    amount = None
    if raw_amount not in (None, ""):
        try:
            amount = float(raw_amount)
        except (TypeError, ValueError):
            return jsonify({"error": "geçerli bir başlangıç tutarı (amount) gerekli"}), 400
        if amount <= 0:
            return jsonify({"error": "tutar sıfırdan büyük olmalı"}), 400
    paper_trading.reset_paper_trading(amount, _resolve_paper_market())
    return jsonify({"status": "ok", "cash": amount})


@app.route("/api/paper/manual-buy", methods=["POST"])
@_login_required
def api_paper_manual_buy():
    """Kullanicinin elle, istedigi an, istedigi tutarla alim yapmasi -
    5-slot limitine artik auto/manual farki olmadan DAHIL (2026-11-03'te
    degistirildi, bkz. paper_trading.manual_buy). swing_stop/swing_target
    (2026-11-10'da eklendi) - zaten taranmis _state["rows"]'tan (EK bir
    Yahoo/DB istegi YOK, price ile AYNI lookup) okunup paper_trading.manual_buy()'a
    gecirilir - auto pozisyonlarin ayni alanlardan beslendigi ATR tabanli
    stop/hedef, artik manuel alimlarda da otomatik hesaplaniyor (kullanici
    istegi: "manuel acik pozisyonlarda hedef al sat neden yok")."""
    data = request.get_json(silent=True) or {}
    ticker = (data.get("ticker") or "").strip().upper()
    try:
        allocation = float(data.get("allocation"))
    except (TypeError, ValueError):
        return jsonify({"error": "geçerli bir tutar (allocation) gerekli"}), 400
    if not ticker:
        return jsonify({"error": "ticker gerekli"}), 400

    market = _resolve_paper_market()  # BIST (TL) ya da USD ($, ABD taramasi)
    if paper_trading.is_ticker_blocked(ticker, market):
        return jsonify({"error": f"{ticker} 'Sorunlu' olarak işaretli - alım yapılamaz. Önce işareti kaldır."}), 400
    state, lock = _scan_state("US" if market == "USD" else "BIST")
    with lock:
        row_by_ticker = {r["ticker"]: r for r in state["rows"]}
    row = row_by_ticker.get(ticker)
    price = row["price"] if row else None
    if price is None or price != price:
        return jsonify({"error": f"{ticker} için güncel fiyat yok"}), 400

    result = paper_trading.manual_buy(
        ticker, allocation, price, row.get("swing_stop"), row.get("swing_target"), market=market
    )
    if result is None:
        return jsonify({"error": "alım başarısız - tutar geçersiz, nakit yetersiz, bu hissede zaten açık pozisyon var ya da pozisyon limiti dolu"}), 400
    return jsonify(result)


@app.route("/api/paper/manual-sell", methods=["POST"])
@_login_required
def api_paper_manual_sell():
    """Kullanicinin elle, istedigi an satmasi - acik olan HERHANGI bir
    pozisyon icin calisir, kaynagi (auto/manual) farketmez (2026-11-02'de
    genisletildi, bkz. paper_trading.manual_sell())."""
    data = request.get_json(silent=True) or {}
    try:
        trade_id = int(data.get("trade_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "geçerli bir trade_id gerekli"}), 400

    positions = {
        p["id"]: p for m in paper_trading.PAPER_MARKETS for p in paper_trading.get_paper_positions(m)
    }
    pos = positions.get(trade_id)
    if pos is None:
        return jsonify({"error": "pozisyon bulunamadı"}), 404

    state, lock = _scan_state("US" if pos["market"] == "USD" else "BIST")
    with lock:
        price_by_ticker = {r["ticker"]: r["price"] for r in state["rows"]}
    price = price_by_ticker.get(pos["ticker"])
    if price is None or price != price:
        return jsonify({"error": f"{pos['ticker']} için güncel fiyat yok"}), 400

    result = paper_trading.manual_sell(trade_id, price)
    if result is None:
        return jsonify({"error": "satış başarısız"}), 400
    return jsonify(result)


@app.route("/api/paper/report-test", methods=["GET", "POST"])
@_login_required
def api_paper_report_test():
    """Saatlik Sanal Al-Sat Telegram raporunu (_maybe_send_hourly_paper_report()'un
    saat basina bir kez gonderdigi AYNI rapor) saat sayacini BEKLEMEDEN
    aninda gonderir - format/metin degisikliklerini test etmek icin. GET'e
    de acik (tarayicidan login olduktan sonra dogrudan URL olarak
    ziyaret edilebilsin diye) - yan etkisi sadece bir Telegram mesaji
    gondermek, kalici bir state degisikligi YOK, bu yuzden GET olmasi
    sakincali degil. KALICI bir ozellik (2026-10-28'de eklenip sonra
    "unutulmus debug endpoint'i" olarak kaldirilan /api/debug/test-telegram
    GIBI DEGIL - login korumali, gecici DEGIL, raporun KENDISI). Telegram
    token/chat_id tanimli olmasa da calisir - `text` alaninda rapor metni
    donar, boylece Telegram kurulu olmadan da formati gorebilirsin;
    `telegram_configured` gercekten gonderilip gonderilmedigini soyler."""
    with _state_lock:
        rows = list(_state["rows"])
    text = paper_trading.send_paper_hourly_report(rows)
    return jsonify({
        "telegram_configured": bool(notification.TELEGRAM_BOT_TOKEN and notification.TELEGRAM_CHAT_ID),
        "text": text,
    })


@app.route("/api/paper/weekly-report-test", methods=["GET", "POST"])
@_login_required
def api_paper_weekly_report_test():
    """Haftalik performans raporunu (_maybe_send_weekly_paper_report()'un
    hafta basina bir kez gonderdigi AYNI rapor) hafta sayacini BEKLEMEDEN
    aninda gonderir - /api/paper/report-test ile AYNI gerekce/desen."""
    text = paper_trading.send_paper_weekly_report()
    return jsonify({
        "telegram_configured": bool(notification.TELEGRAM_BOT_TOKEN and notification.TELEGRAM_CHAT_ID),
        "text": text,
    })


# scanner_bist import edilirken DB/tablolar zaten hazirlandi (bkz.
# scanner._init_db()). Arka plan tarama thread'leri modul SEVIYESINDE
# baslatiliyor (fonksiyon/if __name__ icinde DEGIL) - boylece hem
# "python3 bist_web.py" ile dogrudan calistirmada (asagidaki
# __main__ bloğu) HEM DE "gunicorn web_bist:app" ile (2026-11-02'de
# Flask'in gelistirme sunucusu yerine gecildi, bkz. CLAUDE.md "Deploy
# sureci" - Werkzeug dev sunucusu production icin tasarlanmamis) import
# edildiginde thread'ler calismaya baslar - gunicorn __main__ bloğunu HIC
# calistirmaz, modul import'u tek tetikleyicidir. gunicorn TEK worker
# (-w 1) ile calistirilmali: birden fazla worker, her biri kendi
# _scan_loop/_market_scan_loop kopyasini baslatip Yahoo'ya KAT KAT istek
# atar VE her worker'in kendi bellek-ici _state/_chart_cache/_paper_last_score
# kopyasi birbirinden habersiz kalir (bkz. bist_scanner.py'deki
# modul-seviyesi state'ler) - bu TEK process/TEK worker varsayimiyla
# tasarlandi, degistirilmemeli.
threading.Thread(target=_scan_loop, daemon=True).start()
threading.Thread(target=_market_scan_loop, daemon=True).start()
us_web.start_us_scan_thread(_scan_lock)

if __name__ == "__main__":
    # Sadece LOKAL gelistirme icin (python3 bist_web.py) - production'da
    # (VPS) artik gunicorn kullaniliyor, bu satir hic calismaz (bkz. yukarida).
    # 127.0.0.1: bu gelistirme sunucusu dogrudan disariya acik degil.
    # threaded=True: bir hisseye tiklandiginda ayni anda atilan 3 istek
    # (history/score-history/indicators) birbirini bloklamasin diye.
    # TEMPLATES_AUTO_RELOAD: HTML/Jinja sablonlari (bu projede TUM JS de -
    # ayri static/js/*.js dosyasi yok, bkz. CLAUDE.md "Frontend dosya bolunmesi" -
    # buralarda, inline <script> olarak) her istekte DISKTEN TAZE okunsun diye
    # (2026-11-09'da eklendi, kullanici istegi: "kod yazarken degisikligi
    # aninda webde gorebilmek"). debug=True/use_reloader DEGIL - SADECE bu
    # config acilarak, reloader'in getirdigi "her .py kaydinda TAM process
    # restart + arka plan tarama thread'lerinin yeniden baslamasi (Yahoo'ya
    # ekstra tarama)" maliyeti/riski ALINMADAN sablon/JS/HTML degisiklikleri
    # aninda yansitiliyor. style.css (statik dosya) zaten her istekte diskten
    # okunuyor, bu config'e ihtiyaci YOK - sadece TARAYICI onbellege alirsa
    # (DevTools'ta "Disable cache" acikken bu olmaz) sert yenileme gerekebilir.
    # Backend .py dosyalarindaki (bist_scanner.py/bist_web.py/
    # settings.py/admin.py) degisiklikler ICIN HALA process'i manuel yeniden
    # baslatmak gerekiyor - Python modulleri bir kez yuklenir, bunu otomatiklestirmek
    # istersen app.run(..., debug=True) / use_reloader=True'yu dene, ama o
    # her .py kaydinda TAM restart (+ ilk istekte yeniden tarama) tetikler.
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
